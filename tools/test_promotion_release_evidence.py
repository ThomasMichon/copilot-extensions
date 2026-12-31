"""Bounded publisher/readback and unchanged frozen-code reuse contract."""
from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

import promotion_artifact_readiness as readiness
import promotion_commit_units as derived
import promotion_unit_contract as contract
import promotion_release_evidence as evidence
import promotion_python_artifacts as artifacts
import reuse_promotion_artifacts as reuse
from promotion_unit_tests.test_release_evidence import CANDIDATE, archive_case as _archive_case
from test_reuse_promotion_artifacts import frozen as _source_release_fixture

source_release = _source_release_fixture
SourceRelease = tuple[Path, Path, dict[str, Any], Any, Any, dict[str, Any]]
ArchiveCase = tuple[dict[str, bytes], dict[str, Any], str, bytes]
archive_case: Callable[[], ArchiveCase] = _archive_case


@pytest.mark.parametrize("failure", ["none", "upload", "download-digest", "tag", "missing-code"])
def test_existing_release_owner_retains_exact_evidence_and_reuses_only_code(
    source_release: SourceRelease, failure: str,
) -> None:
    directory, restored, index, server, _attestations, kwargs = source_release
    files, receipt, digest, _ = archive_case()
    dev = kwargs["dev_head"]
    receipt["dev_sha"] = dev
    receipt_raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(receipt_raw).hexdigest()
    packet = directory.parent / "unit-packet"
    packet.mkdir()
    for name, raw in files.items():
        (packet / name).write_bytes(raw)
    server.failure = None if failure == "none" else failure
    if failure == "tag":
        server.target = "f" * 40
    elif failure == "missing-code":
        del server.assets[artifacts.INDEX_NAME]
    arguments = dict(
        packet_directory=packet, repository=kwargs["repository"],
        tag=f"python-artifacts-{dev}", dev_sha=dev, candidate_sha=CANDIDATE,
        index=index, receipt=receipt, qualification_digest=digest,
    )
    before = list(server.writes)
    if failure != "none":
        with pytest.raises((ValueError, artifacts.PromotionArtifactError)):
            evidence.publish_evidence(directory, **arguments)
        return
    result = evidence.publish_evidence(directory, **arguments)
    assert result["filename"] in server.assets
    assert result["qualification_digest"] == digest and result["packet_digest"] == receipt["packet_digest"]
    assert server.writes[:-1] == before
    assert server.writes[-1][0] == "api" and "POST" in server.writes[-1]
    assert server.writes[-1][-1].endswith(f"/releases/1/assets?name={result['filename']}")
    writes = list(server.writes)
    assert evidence.publish_evidence(directory, **arguments) == result
    assert server.writes == writes
    assert readiness.verify_ready_artifacts(
        directory, repository=kwargs["repository"], candidate_commit=CANDIDATE,
        dev_head=dev, repo=kwargs["repo"],
    ) == f"python-artifacts-{dev}"
    assert reuse.reuse_artifacts(restored, **kwargs) == index
    assert {path.name for path in restored.iterdir()} == {path.name for path in directory.iterdir()}
    downloads = [options for argv, options in server.calls if options.get("binary")]
    assert downloads and all(options.get("verification") for options in downloads)


@pytest.mark.parametrize("count,existing", [(63, False), (64, False), (63, True), (64, True)])
def test_new_evidence_cannot_overfill_release_and_existing_evidence_reuses_at_capacity(
    source_release: SourceRelease, count: int, existing: bool,
) -> None:
    directory, restored, index, server, _attestations, kwargs = source_release
    files, receipt, _digest, _raw = archive_case()
    dev = kwargs["dev_head"]
    receipt["dev_sha"] = dev

    def retain_fixture(candidate: str) -> None:
        value = {**receipt, "candidate_sha": candidate}
        receipt_raw = (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode()
        digest = hashlib.sha256(receipt_raw).hexdigest()
        raw = evidence.evidence_archive(
            files, value, dev_sha=dev, candidate_sha=candidate, qualification_digest=digest,
        )
        archive_digest = hashlib.sha256(raw).hexdigest()
        name = evidence.evidence_name(dev, candidate, archive_digest)
        server.assets[name] = {
            "id": max(asset["id"] for asset in server.assets.values()) + 1,
            "name": name, "state": "uploaded", "size": len(raw),
            "digest": "sha256:" + archive_digest, "payload": raw,
        }

    if existing:
        retain_fixture(CANDIDATE)
    for number in range(count - int(existing)):
        retain_fixture(f"{number:040x}")
    packet = directory.parent / "unit-packet"
    packet.mkdir()
    for name, raw in files.items():
        (packet / name).write_bytes(raw)
    receipt_raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    before, writes = dict(server.assets), list(server.writes)
    arguments = dict(
        packet_directory=packet, repository=kwargs["repository"],
        tag=f"python-artifacts-{dev}", dev_sha=dev, candidate_sha=CANDIDATE,
        index=index, receipt=receipt, qualification_digest=hashlib.sha256(receipt_raw).hexdigest(),
    )
    if count == 64 and not existing:
        with pytest.raises(artifacts.PromotionArtifactError, match="capacity"):
            evidence.publish_evidence(directory, **arguments)
        assert server.assets == before and server.writes == writes
        return
    result = evidence.publish_evidence(directory, **arguments)
    assert result["filename"] in server.assets
    assert len(server.assets) == len(before) + int(not existing)
    assert len(server.writes) == len(writes) + int(not existing)
    assert reuse.reuse_artifacts(restored, **kwargs) == index
    assert {path.name for path in restored.iterdir()} == {path.name for path in directory.iterdir()}


def test_complete_source_subjects_preserve_opaque_index_and_original_code_reuse(
    source_release: SourceRelease, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import promotion_source_archive as source_io
    from promotion_complete_source import canonical_bytes
    from promotion_unit_tests.test_complete_source import case as _case

    case: Callable[[], tuple[dict[str, bytes], dict[str, Any]]] = _case

    directory, restored, index, server, _attestations, kwargs = source_release
    files, identity = case()
    receipt = {
        **{key: identity[key] for key in ("candidate_sha", "tree")},
        "dev_sha": kwargs["dev_head"], "main_before": kwargs["main_before"],
        "control_sha": kwargs["main_before"], "profile": "candidate-units-v3",
    }
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    subjects = directory.parent / "complete-source"
    monkeypatch.setattr(source_io, "read_tree", lambda *args, **kwargs: files)
    source_io.prepare_source(
        subjects, repo=kwargs["repo"], index_raw=before[artifacts.INDEX_NAME], receipt=receipt,
    )
    result = evidence.publish_complete_source(
        directory, source_directory=subjects, repository=kwargs["repository"],
        tag=f"python-artifacts-{kwargs['dev_head']}", index=index, receipt=receipt,
        qualification_digest=hashlib.sha256(canonical_bytes(receipt)).hexdigest(),
    )
    assert len(result["assets"]) == 2
    assert all(item["filename"] in server.assets for item in result["assets"])
    assert {path.name: path.read_bytes() for path in directory.iterdir()} == before
    assert reuse.reuse_artifacts(restored, **kwargs) == index
    assert {path.name: path.read_bytes() for path in restored.iterdir()} == before


@pytest.mark.parametrize(
    "unit_profile", [None, contract.CANDIDATE_PROFILE, derived.PROFILE, derived.CANDIDATE_PROFILE],
)
def test_derived_packet_publishes_within_its_own_file_bound(
    source_release: SourceRelease, monkeypatch: pytest.MonkeyPatch, unit_profile: str | None,
) -> None:
    directory, _restored, index, server, _attestations, kwargs = source_release
    files, receipt, _digest, _raw = archive_case()
    dev = kwargs["dev_head"]
    receipt["dev_sha"] = dev
    if unit_profile is not None:
        receipt["unit_profile"] = unit_profile
    receipt_raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    digest = hashlib.sha256(receipt_raw).hexdigest()
    assert evidence.member_bound(receipt) == (
        derived.MAX_DERIVED_FILE_BYTES if unit_profile in (derived.PROFILE, derived.CANDIDATE_PROFILE)
        else contract.MAX_UNIT_EVIDENCE_FILE_BYTES
    )
    packet = directory.parent / "unit-packet"
    packet.mkdir()
    for name, raw in files.items():
        (packet / name).write_bytes(raw)
    size = max(len(raw) for raw in files.values())
    monkeypatch.setattr(evidence, "MAX_UNIT_EVIDENCE_FILE_BYTES", size - 1)
    monkeypatch.setattr(derived, "MAX_DERIVED_FILE_BYTES", size)
    arguments = dict(
        packet_directory=packet, repository=kwargs["repository"],
        tag=f"python-artifacts-{dev}", dev_sha=dev, candidate_sha=CANDIDATE,
        index=index, receipt=receipt, qualification_digest=digest,
    )
    before, writes = dict(server.assets), list(server.writes)
    if unit_profile not in (derived.PROFILE, derived.CANDIDATE_PROFILE):
        with pytest.raises(ValueError, match="byte bound"):
            evidence.publish_evidence(directory, **arguments)
        with pytest.raises(ValueError, match="bounded unit packet"):
            evidence.evidence_archive(
                files, receipt, dev_sha=dev, candidate_sha=CANDIDATE, qualification_digest=digest,
            )
        assert server.assets == before and server.writes == writes
        return
    result = evidence.publish_evidence(directory, **arguments)
    assert result["filename"] in server.assets
    monkeypatch.setattr(derived, "MAX_DERIVED_FILE_BYTES", size - 1)
    with pytest.raises(ValueError, match="bounded unit packet"):
        evidence.evidence_archive(
            files, receipt, dev_sha=dev, candidate_sha=CANDIDATE, qualification_digest=digest,
        )
