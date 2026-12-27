"""Data-only release evidence, immutable metadata and exact file-bound controls."""
from __future__ import annotations

import copy
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import zipfile
from types import ModuleType, SimpleNamespace
from typing import IO, Any

import pytest

import candidate_qualification_receipt as receipt_contract
import promotion_artifact_readiness as readiness
import promotion_complete_source as source
import promotion_release_evidence as evidence
import promotion_unit_packet as packet
from promotion_python_artifacts import PromotionArtifactError
import publish_python_artifacts as publisher

DEV, CANDIDATE = "a" * 40, "b" * 40
JsonObject = dict[str, Any]


def bound(module: ModuleType, name: str) -> object:
    """The value a module itself binds, including one it imports from a shared contract."""
    return vars(module)[name]


def archive_case() -> tuple[dict[str, bytes], JsonObject, str, bytes]:
    files = {name: b"{}\n" for name in receipt_contract.PACKET_FILES}
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
    receipt: JsonObject = {
        "profile": "candidate-units-v3", "dev_sha": DEV, "candidate_sha": CANDIDATE,
        "packet_files": hashes,
        "packet_digest": receipt_contract.canonical_digest({
            "manifest_file_sha256": hashes["unit-manifest.json"],
            "proof_sha256": hashes["unit-proof.json"], "coverage_sha256": hashes["coverage.json"],
        }),
    }
    raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    return files, receipt, hashlib.sha256(raw).hexdigest(), raw


def metadata(candidate: str = CANDIDATE) -> JsonObject:
    digest = "c" * 64
    return {
        "id": 2, "name": evidence.evidence_name(DEV, candidate, digest),
        "digest": "sha256:" + digest, "state": "uploaded", "size": 123,
    }


def test_release_archive_retains_exact_packet_and_qualification_without_source_files() -> None:
    files, receipt, digest, receipt_raw = archive_case()
    arguments = {"dev_sha": DEV, "candidate_sha": CANDIDATE, "qualification_digest": digest}
    raw = evidence.evidence_archive(files, receipt, **arguments)
    assert evidence.evidence_archive(files, receipt, **arguments) == raw
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        assert set(archive.namelist()) == {*receipt_contract.PACKET_FILES, "qualification.json"}
        assert {name: archive.read(name) for name in receipt_contract.PACKET_FILES} == files
        assert archive.read("qualification.json") == receipt_raw
        assert all(member.date_time == (1980, 1, 1, 0, 0, 0) for member in archive.infolist())
    name = evidence.evidence_name(DEV, CANDIDATE, hashlib.sha256(raw).hexdigest())
    assert DEV in name and CANDIDATE in name and len(name) <= 255


@pytest.mark.parametrize("change", ["missing-file", "extra-file", "packet-byte", "qualification", "source", "candidate"])
def test_release_archive_refuses_any_departure_from_verified_qualification(change: str) -> None:
    files, receipt, digest, _ = archive_case()
    if change == "missing-file":
        del files["coverage.json"]
    elif change == "extra-file":
        files["source.py"] = b"pass\n"
    elif change == "packet-byte":
        files["coverage.json"] += b" "
    elif change == "qualification":
        receipt["packet_digest"] = "f" * 64
    elif change == "source":
        receipt["dev_sha"] = "f" * 40
    else:
        receipt["candidate_sha"] = "f" * 40
    with pytest.raises(ValueError):
        evidence.evidence_archive(
            files, receipt, dev_sha=DEV, candidate_sha=CANDIDATE, qualification_digest=digest,
        )


@pytest.mark.parametrize("change", ["source", "name", "digest", "size-bool", "size-over", "id-bool", "state"])
def test_only_bounded_hash_named_same_source_auxiliary_metadata_is_admitted(change: str) -> None:
    asset = metadata()
    assert evidence.supplementary_evidence_asset(asset, DEV)
    if change == "source":
        asset["name"] = asset["name"].replace(DEV, "f" * 40)
    elif change == "name":
        asset["name"] = "coverage.json"
    elif change == "digest":
        asset["digest"] = "sha256:" + "f" * 64
    elif change == "size-bool":
        asset["size"] = True
    elif change == "size-over":
        asset["size"] = evidence.MAX_EVIDENCE_BYTES + 1
    elif change == "id-bool":
        asset["id"] = True
    else:
        asset["state"] = "new"
    assert not evidence.supplementary_evidence_asset(asset, DEV)


@pytest.mark.parametrize(("outcome", "retry"), [
    ("timeout-complete", False), ("timeout-partial", True), ("rate-limit-partial", True),
    ("long-rate-limit", False), ("denied", False), ("owner-changed", False), ("second-timeout", True),
    ("fresh-404", True), ("old-404", False), ("fresh-404-owner-changed", False), ("foreign-url", False),
])
def test_supplementary_upload_reconciles_before_bounded_retry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str, retry: bool,
) -> None:
    subjects = {"archive.zip": b"archive", "manifest.json": b"manifest"}
    present: dict[str, dict[str, int]] = {"code": {"id": 1}}
    tag = f"python-artifacts-{DEV}"
    writes: list[str] = []
    delays: list[int] = []
    downloads: list[tuple[str, int, str]] = []
    release_reads: list[str] = []

    def read_release(_repository: str, expected_tag: str) -> JsonObject:
        release_reads.append(expected_tag)
        new_owner = outcome.endswith("owner-changed") and len(release_reads) > 1
        release_id = 8 if new_owner else 7
        published = datetime.now(timezone.utc) - timedelta(minutes=90 if outcome == "old-404" else 13)
        host = "example.invalid" if outcome == "foreign-url" else "uploads.github.com"
        return {
            "id": release_id, "published_at": published.isoformat(),
            "upload_url": f"https://{host}/repos/example/plugins/releases/{release_id}/assets{{?name,label}}",
        }

    def assets(
        _repository: str, release: JsonObject, expected: dict[str, str],
        *, pending_evidence: tuple[str, ...] = (),
    ) -> dict[str, dict[str, int]]:
        assert release["id"] == 7
        assert expected == {"code": "0" * 64, **{
            name: hashlib.sha256(raw).hexdigest() for name, raw in subjects.items()
        }}
        if pending_evidence:
            assert pending_evidence == tuple(subjects)
        return present.copy()

    def upload(args: list[str], *, timeout: float) -> SimpleNamespace:
        assert args[:9] == [
            "api", "--hostname", "github.com", "--include", "--method", "POST",
            "--header", "Content-Type: application/octet-stream", "--input",
        ]
        path = Path(args[9])
        assert args[10] == f"https://uploads.github.com/repos/example/plugins/releases/7/assets?name={path.name}"
        assert 0 < timeout <= 120 and path.read_bytes() == subjects[path.name]
        writes.append(path.name)
        if path.name == "archive.zip":
            present["archive.zip"] = {"id": 2}
            return SimpleNamespace(returncode=0)
        if len(writes) == 3 and outcome != "second-timeout":
            present["manifest.json"] = {"id": 3}
            return SimpleNamespace(returncode=0)
        if outcome == "denied":
            return SimpleNamespace(returncode=1, stdout="HTTP/2 403 Forbidden\n\n", stderr="Resource not accessible")
        if outcome == "timeout-complete":
            present["manifest.json"] = {"id": 3}
        if "rate-limit" in outcome:
            delay = 7 if outcome == "rate-limit-partial" else 60
            return SimpleNamespace(returncode=1, stdout=f"HTTP/2 429\nRetry-After: {delay}\n\n", stderr="limited")
        if "404" in outcome:
            return SimpleNamespace(returncode=1, stdout="HTTP/2 404 Not Found\n\n", stderr="gh: Not Found (HTTP 404)")
        raise subprocess.TimeoutExpired(args, timeout)

    monkeypatch.setattr(readiness, "_expected", lambda *_: {"code": "0" * 64})
    monkeypatch.setattr(readiness, "_read_release", read_release)
    monkeypatch.setattr(readiness, "_assets", assets)
    monkeypatch.setattr(publisher, "_tag_commit", lambda *_: DEV)
    monkeypatch.setattr(publisher, "_gh", upload)
    monkeypatch.setattr(publisher, "verify_asset_downloads", lambda _r, rows: downloads.extend(rows))
    import time

    monkeypatch.setattr(time, "sleep", delays.append)

    def publish() -> JsonObject:
        return evidence._publish_subjects(
            tmp_path, subjects=subjects, repository="example/plugins", tag=tag, dev_sha=DEV, index={},
        )

    if outcome in {"owner-changed", "second-timeout", "long-rate-limit", "denied",
                   "old-404", "fresh-404-owner-changed", "foreign-url"}:
        with pytest.raises((ValueError, subprocess.TimeoutExpired, PromotionArtifactError)):
            publish()
        assert not downloads
    else:
        assert publish().keys() == present.keys()
        assert [row[1] for row in downloads] == [2, 3]
    assert writes == ([] if outcome == "foreign-url" else ["archive.zip", "manifest.json"]) + (
        ["manifest.json"] if retry else []
    )
    expected_delays = [7] if outcome == "rate-limit-partial" else [5, 5] if outcome == "second-timeout" else (
        [] if outcome in {"long-rate-limit", "denied", "old-404", "foreign-url"} else [5]
    )
    assert delays == expected_delays


@pytest.mark.parametrize("change", ["none", "duplicate", "foreign-source", "bad-digest", "unknown", "too-many"])
def test_readiness_keeps_the_exact_code_inventory_with_only_defined_auxiliary_evidence(
    monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    digest = "d" * 64
    index = {"name": "index.json", "id": 1, "digest": "sha256:" + digest, "state": "uploaded"}
    extra = metadata()
    assets = [index, extra]
    if change == "duplicate":
        assets.append(copy.deepcopy(extra))
    elif change == "foreign-source":
        extra["name"] = extra["name"].replace(DEV, "f" * 40)
    elif change == "bad-digest":
        extra["digest"] = "sha256:" + "f" * 64
    elif change == "unknown":
        extra["name"] = "other.zip"
    elif change == "too-many":
        assets = [index, *[metadata(f"{number:040x}") for number in range(65)]]

    def read(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs == {"verification": True, "timeout": 120}
        return SimpleNamespace(returncode=0, stdout=json.dumps([assets]), stderr="")

    monkeypatch.setattr(publisher, "_gh", read)
    arguments = ("example/plugins", {"id": 11, "tag_name": f"python-artifacts-{DEV}"}, {"index.json": digest})
    if change == "none":
        assert readiness._assets(*arguments) == {"index.json": index}
    else:
        with pytest.raises(PromotionArtifactError):
            readiness._assets(*arguments)


def test_actual_file_boundary_is_shared_by_local_reads_and_hosted_archive_admission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 192 * 1024 * 1024
    assert (
        bound(packet, "MAX_UNIT_EVIDENCE_FILE_BYTES") == bound(receipt_contract, "MAX_UNIT_EVIDENCE_FILE_BYTES")
        == bound(evidence, "MAX_UNIT_EVIDENCE_FILE_BYTES") == limit
    )
    probe = tmp_path / "small.json"
    probe_raw = b'{"ok":1}\n'
    probe.write_bytes(probe_raw)
    original_open = type(probe).open
    requested_reads: list[int] = []

    class ObservedRead:
        def __init__(self, stream: IO[bytes]) -> None:
            self.stream = stream

        def __getattr__(self, name: str) -> Any:
            return getattr(self.stream, name)

        def __enter__(self) -> ObservedRead:
            self.stream.__enter__()
            return self

        def __exit__(self, *args: Any) -> Any:
            return self.stream.__exit__(*args)

        def read(self, requested: int) -> bytes:
            requested_reads.append(requested)
            return self.stream.read(requested)

    def observed_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        stream = original_open(path, *args, **kwargs)
        return ObservedRead(stream) if path == probe else stream

    with monkeypatch.context() as patch:
        patch.setattr(type(probe), "open", observed_open)
        assert packet._read_file(tmp_path, probe.name) == (probe_raw, {"ok": 1})
        assert receipt_contract.regular_bytes(tmp_path, probe.name) == probe_raw
    assert requested_reads and max(requested_reads) <= 1 << 20

    for reader in ("packet", "regular"):
        for extra, oversized in ((b" " * 16, False), (b" " * 64, True)):
            probe.write_bytes(probe_raw)
            grew = False

            def growing_open(path: Path, *args: Any, **kwargs: Any) -> Any:
                nonlocal grew
                if path == probe and args == ("rb",) and not grew:
                    grew = True
                    with original_open(path, "ab") as output:
                        output.write(extra)
                return original_open(path, *args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(type(probe), "open", growing_open)
                patch.setattr(packet, "MAX_UNIT_EVIDENCE_FILE_BYTES", 64)

                def read_probe() -> bytes:
                    if reader == "packet":
                        return packet._read_file(tmp_path, probe.name)[0]
                    return receipt_contract.regular_bytes(tmp_path, probe.name, max_bytes=64)

                if oversized:
                    with pytest.raises(ValueError, match="limit|bound"):
                        read_probe()
                else:
                    assert read_probe() == probe_raw + extra
    probe.unlink()
    prefix, suffix = b'{"padding":"', b'"}'
    raw = prefix + b"x" * (limit - len(prefix) - len(suffix)) + suffix
    path = tmp_path / "coverage.json"
    path.write_bytes(raw)
    with monkeypatch.context() as patch:
        patch.setattr(json, "dumps", lambda *_a, **_k: pytest.fail(
            "packet reads must not serialize a second evidence-sized buffer",
        ))
        observed, value = packet._read_file(tmp_path, "coverage.json")
        finite_path = tmp_path / "finite.json"
        finite_path.write_bytes(b'{"nested":[{"number":1.25,"literal":"NaN"}]}')
        assert packet._read_file(tmp_path, "finite.json")[1]["nested"][0] == {
            "number": 1.25, "literal": "NaN",
        }
        for token in (b"NaN", b"Infinity", b"-Infinity", b"1e1000", b"-1e1000"):
            finite_path.write_bytes(b'{"nested":[{"number":' + token + b'}]}')
            with pytest.raises(ValueError, match="nonfinite"):
                packet._read_file(tmp_path, "finite.json")
        finite_path.unlink()
    assert observed == raw and len(value["padding"]) == limit - len(prefix) - len(suffix)
    del observed, value
    assert receipt_contract.regular_bytes(tmp_path, "coverage.json", max_bytes=limit) == raw
    with pytest.raises(ValueError, match="bound"):
        receipt_contract.regular_bytes(tmp_path, "coverage.json")
    files = {name: raw if name == "coverage.json" else b"{}" for name in receipt_contract.PACKET_FILES}
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as output:
        for name, content in files.items():
            output.writestr(name, content)
    archive_raw = archive.getvalue()
    hashes = {name: hashlib.sha256(content).hexdigest() for name, content in files.items()}
    receipt_contract.verify_archive(
        archive_raw, expected_digest="sha256:" + hashlib.sha256(archive_raw).hexdigest(),
        expected_size=len(archive_raw),
        packet_files=hashes,
    )
    _, receipt, _, _ = archive_case()
    receipt["packet_files"] = hashes
    receipt["packet_digest"] = receipt_contract.canonical_digest({
        "manifest_file_sha256": hashes["unit-manifest.json"],
        "proof_sha256": hashes["unit-proof.json"], "coverage_sha256": hashes["coverage.json"],
    })
    receipt_raw = (json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n").encode()
    release_raw = evidence.evidence_archive(
        files, receipt, dev_sha=DEV, candidate_sha=CANDIDATE,
        qualification_digest=hashlib.sha256(receipt_raw).hexdigest(),
    )
    with zipfile.ZipFile(io.BytesIO(release_raw)) as retained:
        assert retained.read("coverage.json") == raw
    del release_raw
    path.write_bytes(raw + b"x")
    with pytest.raises(ValueError, match="bounded"):
        packet._read_file(tmp_path, "coverage.json")
    with pytest.raises(ValueError, match="bound"):
        receipt_contract.regular_bytes(tmp_path, "coverage.json", max_bytes=limit)
    with pytest.raises(ValueError, match="bounded unit packet"):
        evidence.evidence_archive(
            {**files, "coverage.json": raw + b"x"}, receipt,
            dev_sha=DEV, candidate_sha=CANDIDATE,
            qualification_digest=hashlib.sha256(receipt_raw).hexdigest(),
        )
    oversized_archive = io.BytesIO()
    with zipfile.ZipFile(oversized_archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as output:
        for name, content in files.items():
            output.writestr(name, content + b"x" if name == "coverage.json" else content)
    oversized_raw = oversized_archive.getvalue()
    with pytest.raises(ValueError, match="member inventory"):
        receipt_contract.verify_archive(
            oversized_raw, expected_digest="sha256:" + hashlib.sha256(oversized_raw).hexdigest(),
            expected_size=len(oversized_raw),
            packet_files=hashes,
        )


def test_unit_file_allowance_does_not_increase_source_or_aggregate_budgets() -> None:
    assert bound(receipt_contract, "MAX_PACKET_FILE_BYTES") == bound(source, "MAX_PACKET_FILE_BYTES") == 128 << 20
    assert bound(evidence, "MAX_PACKET_FILE_BYTES") == 128 << 20
    assert receipt_contract.MAX_PACKET_BYTES == 384 << 20
    assert receipt_contract.MAX_ARCHIVE_BYTES == (384 << 20) + (64 << 10)
    assert evidence.MAX_EVIDENCE_BYTES == (512 << 20) + (64 << 10)
    assert source.MAX_SOURCE_BYTES == 512 << 20
    assert source.MAX_SOURCE_FILES == 100_000
    assert evidence.MAX_EVIDENCE_ASSETS == 64
    for kind, extension, limit in (
        ("unit-evidence", "zip", (512 << 20) + (64 << 10)),
        ("complete-source", "zip", 512 << 20),
        ("source-manifest", "json", 128 << 20),
    ):
        asset = {
            **metadata(),
            "name": f"promotion-{kind}-{DEV}-{CANDIDATE}-sha256-{'c' * 64}.{extension}",
            "size": limit,
        }
        assert evidence.supplementary_evidence_asset(asset, DEV)
        asset["size"] += 1
        assert not evidence.supplementary_evidence_asset(asset, DEV)


@pytest.mark.parametrize("count,existing", [(63, False), (64, False), (63, True), (64, True)])
def test_evidence_capacity_preflight_distinguishes_new_upload_from_existing_readback(
    monkeypatch: pytest.MonkeyPatch, count: int, existing: bool,
) -> None:
    digest, name = "d" * 64, metadata()["name"]
    expected = {"index.json": digest, name: "c" * 64}
    index = {"name": "index.json", "id": 1, "digest": "sha256:" + digest, "state": "uploaded"}
    assets = [index, *[metadata(f"{number:040x}") for number in range(count - int(existing))]]
    if existing:
        assets.append(metadata())
    before = copy.deepcopy(assets)
    calls: list[list[str]] = []

    def read(argv: list[str], **kwargs: Any) -> SimpleNamespace:
        assert argv[0] == "api" and kwargs == {"verification": True, "timeout": 120}
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=json.dumps([assets]), stderr="")

    monkeypatch.setattr(publisher, "_gh", read)
    arguments = ("example/plugins", {"id": 11, "tag_name": f"python-artifacts-{DEV}"}, expected)
    if count == 64 and not existing:
        with pytest.raises(PromotionArtifactError, match="capacity"):
            readiness._assets(*arguments, pending_evidence=name)
    else:
        result = readiness._assets(*arguments, pending_evidence=name)
        assert (name in result) is existing
    assert len(calls) == 1 and assets == before
