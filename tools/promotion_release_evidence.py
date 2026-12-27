"""Retain qualified unit evidence on its existing Dev-owned artifact release."""
from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any
import zipfile

from artifact_attestation import INDEX_NAME
from artifact_source_build import PromotionArtifactError
from candidate_qualification_receipt import (
    PACKET_FILES, canonical_digest, regular_bytes,
)
from promotion_unit_contract import MAX_PACKET_FILE_BYTES, MAX_UNIT_EVIDENCE_FILE_BYTES
import promotion_commit_units as derived_units
from artifact_release_discovery import (
    EVIDENCE_PREFIXES as EVIDENCE_PREFIXES,
    MAX_EVIDENCE_ASSETS as MAX_EVIDENCE_ASSETS,
    MAX_EVIDENCE_BYTES as MAX_EVIDENCE_BYTES,
    supplementary_evidence_asset as supplementary_evidence_asset,
)

_SHA = re.compile(r"[0-9a-f]{40}")
_UPLOAD_TIMEOUT = 120
_UPLOAD_BACKOFF = 5
_RATE_LIMIT = re.compile(r"(?im)^.*HTTP (?:429\b|403:\s+(?:API rate limit|You have exceeded a secondary rate limit))")
_RETRY_AFTER = re.compile(r"(?im)^\s*retry-after:\s*([0-9]{1,2})\s*$")


def evidence_name(dev_sha: str, candidate_sha: str, digest: str) -> str:
    if (
        not all(isinstance(value, str) and _SHA.fullmatch(value) for value in (dev_sha, candidate_sha))
        or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
    ):
        raise ValueError("invalid release evidence identity")
    return f"promotion-unit-evidence-{dev_sha}-{candidate_sha}-sha256-{digest}.zip"


def member_bound(receipt: object) -> int:
    """Derived packets measure every executed module, so they keep their larger file bound."""
    profile = receipt.get("unit_profile") if isinstance(receipt, dict) else None
    if profile in (derived_units.PROFILE, derived_units.CANDIDATE_PROFILE):
        return derived_units.MAX_DERIVED_FILE_BYTES
    return MAX_UNIT_EVIDENCE_FILE_BYTES


def evidence_archive(
    files: dict[str, bytes], receipt: dict[str, Any], *, dev_sha: str, candidate_sha: str,
    qualification_digest: str,
) -> bytes:
    evidence_name(dev_sha, candidate_sha, qualification_digest)
    if not isinstance(receipt, dict):
        raise ValueError("release evidence qualification must be an object")
    bound = member_bound(receipt)
    if (
        not isinstance(files, dict) or set(files) != set(PACKET_FILES)
        or any(not isinstance(raw, bytes) or not 0 < len(raw) <= bound for raw in files.values())
    ):
        raise ValueError("release evidence must retain exactly the bounded unit packet")
    receipt_raw = (
        json.dumps(receipt, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n"
    ).encode()
    hashes = {name: hashlib.sha256(raw).hexdigest() for name, raw in files.items()}
    packet_digest = canonical_digest({
        "manifest_file_sha256": hashes["unit-manifest.json"],
        "proof_sha256": hashes["unit-proof.json"], "coverage_sha256": hashes["coverage.json"],
    })
    if (
        not 0 < len(receipt_raw) <= MAX_PACKET_FILE_BYTES
        or hashlib.sha256(receipt_raw).hexdigest() != qualification_digest
        or receipt.get("profile") not in ("source-units-v2", "candidate-units-v3")
        or receipt.get("dev_sha") != dev_sha or receipt.get("candidate_sha") != candidate_sha
        or receipt.get("packet_files") != hashes or receipt.get("packet_digest") != packet_digest
    ):
        raise ValueError("release evidence differs from the verified qualification")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, raw in sorted({**files, "qualification.json": receipt_raw}.items()):
            member = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            member.create_system = 3
            member.compress_type = zipfile.ZIP_DEFLATED
            member.external_attr = 0o100600 << 16
            archive.writestr(member, raw, compresslevel=9)
    raw = output.getvalue()
    if len(raw) > MAX_EVIDENCE_BYTES:
        raise ValueError("release evidence archive exceeds its byte bound")
    return raw


def publish_evidence(
    directory: Path, *, packet_directory: Path, repository: str, tag: str,
    dev_sha: str, candidate_sha: str, index: dict[str, Any], receipt: dict[str, Any],
    qualification_digest: str,
) -> dict[str, Any]:
    if (
        tag != f"python-artifacts-{dev_sha}" or packet_directory.is_symlink()
        or {path.name for path in packet_directory.iterdir()} != set(PACKET_FILES)
    ):
        raise ValueError("release evidence has a different owner or packet inventory")
    raw = evidence_archive(
        {
            name: regular_bytes(packet_directory, name, max_bytes=member_bound(receipt))
            for name in PACKET_FILES
        },
        receipt, dev_sha=dev_sha, candidate_sha=candidate_sha,
        qualification_digest=qualification_digest,
    )
    digest = hashlib.sha256(raw).hexdigest()
    name = evidence_name(dev_sha, candidate_sha, digest)
    assets = _publish_subjects(
        directory, subjects={name: raw}, repository=repository, tag=tag, dev_sha=dev_sha, index=index,
    )
    return {
        "filename": name, "sha256": digest, "asset_id": assets[name]["id"],
        "packet_digest": receipt["packet_digest"], "qualification_digest": qualification_digest,
    }


def _publish_subjects(
    directory: Path, *, subjects: dict[str, bytes], repository: str, tag: str,
    dev_sha: str, index: dict[str, Any],
) -> dict[str, Any]:
    import promotion_artifact_readiness as readiness
    import publish_python_artifacts as publisher

    if tag != f"python-artifacts-{dev_sha}":
        raise ValueError("supplementary subjects have a different release owner")
    digests = {name: hashlib.sha256(raw).hexdigest() for name, raw in subjects.items()}
    expected = {**readiness._expected(directory, index), **digests}
    release = readiness._read_release(repository, tag)
    if release is None or publisher._tag_commit(repository, tag) != dev_sha:
        raise ValueError("release evidence owner is unavailable or changed")
    assets = readiness._assets(repository, release, expected, pending_evidence=tuple(subjects))
    if set(expected) - set(assets) - subjects.keys():
        raise ValueError("release code-artifact readiness changed before evidence publication")
    missing = [name for name in subjects if name not in assets]
    if missing:
        with tempfile.TemporaryDirectory(prefix="promotion-unit-evidence-") as temporary:
            for name in missing:
                (Path(temporary) / name).write_bytes(subjects[name])
            # Resolve gh through the publisher at call time: it is the seam tests replace.
            gh = getattr(publisher, "_gh")
            allow_retry = True
            while missing:
                args = ["release", "upload", tag, "--repo", repository,
                        *(str(Path(temporary) / name) for name in missing)]
                try:
                    upload = gh(args, timeout=_UPLOAD_TIMEOUT)
                except subprocess.TimeoutExpired as error:
                    failure: Exception = error
                    delay = _UPLOAD_BACKOFF
                else:
                    if not upload.returncode:
                        assets = readiness._assets(repository, release, expected)
                        break
                    failure = PromotionArtifactError(
                        f"gh failed ({upload.returncode}):\n{upload.stdout}\n{upload.stderr}"
                    )
                    if not _RATE_LIMIT.search(upload.stderr):
                        raise failure
                    match = _RETRY_AFTER.search(upload.stderr)
                    delay = max(_UPLOAD_BACKOFF, int(match[1])) if match else 0
                if 0 < delay <= 15:
                    time.sleep(delay)
                # An upload can finish on the server after the client loses its response.
                fresh = readiness._read_release(repository, tag)
                if fresh is None or fresh["id"] != release["id"] or publisher._tag_commit(repository, tag) != dev_sha:
                    raise ValueError("release evidence owner changed after an unconfirmed upload") from failure
                assets = readiness._assets(repository, fresh, expected, pending_evidence=tuple(subjects))
                if set(expected) - set(assets) - subjects.keys():
                    raise ValueError("release code-artifact readiness changed after an unconfirmed upload") from failure
                missing = [name for name in missing if name not in assets]
                if missing and (not allow_retry or not 0 < delay <= 15):
                    raise failure
                allow_retry = False
    if assets.keys() != expected.keys():
        raise ValueError("release evidence or code-artifact publication is incomplete")
    publisher.verify_asset_downloads(repository, [
        (f"{tag}/{name}", assets[name]["id"], digest) for name, digest in digests.items()
    ])
    if publisher._tag_commit(repository, tag) != dev_sha:
        raise ValueError("release evidence owner changed during readback")
    return assets


def publish_complete_source(
    directory: Path, *, source_directory: Path, repository: str, tag: str,
    index: dict[str, Any], receipt: dict[str, Any], qualification_digest: str,
) -> dict[str, Any]:
    """Use the existing Dev publisher only after fresh exact-subject admission."""
    import publish_python_artifacts as publisher
    from promotion_source_archive import read_source_assets, source_identity

    identity = source_identity(
        (directory / INDEX_NAME).read_bytes(), receipt,
        qualification_digest=qualification_digest,
    )
    if json.loads((directory / INDEX_NAME).read_bytes()) != index:
        raise ValueError("complete-source publication index changed after admission")
    subjects = read_source_assets(source_directory, identity=identity)
    with tempfile.TemporaryDirectory(prefix="promotion-source-admission-") as temporary:
        for name, raw in subjects.items():
            subject = Path(temporary) / name
            subject.write_bytes(raw)
            publisher.verify_attestation_subject(
                subject, repository=repository,
                signer_digest=identity["control_sha"], source_digest=identity["control_sha"],
                source_ref="refs/heads/main",
            )
    assets = _publish_subjects(
        directory, subjects=subjects, repository=repository, tag=tag,
        dev_sha=identity["dev_sha"], index=index,
    )
    return {
        **identity,
        "assets": [
            {"filename": name, "sha256": hashlib.sha256(raw).hexdigest(), "asset_id": assets[name]["id"]}
            for name, raw in sorted(subjects.items())
        ],
    }


def publish_build_source(
    directory: Path, *, source_directory: Path, repository: str, tag: str,
    index: dict[str, Any], candidate_sha: str, tree: str, main_before: str, signer_digest: str,
) -> dict[str, Any]:
    """Retain original inputs before qualification; do not issue a landing receipt."""
    import publish_python_artifacts as publisher
    from promotion_build_source import build_identity
    from promotion_source_archive import read_build_assets

    index_raw = (directory / INDEX_NAME).read_bytes()
    identity = build_identity(index_raw, candidate_sha=candidate_sha, tree=tree, main_before=main_before)
    if json.loads(index_raw) != index or signer_digest != identity["control_sha"]:
        raise ValueError("original build-source publication differs from trusted admission")
    subjects = read_build_assets(source_directory, identity=identity)
    with tempfile.TemporaryDirectory(prefix="promotion-build-admission-") as temporary:
        for name, raw in subjects.items():
            subject = Path(temporary) / name
            subject.write_bytes(raw)
            publisher.verify_attestation_subject(
                subject, repository=repository, signer_digest=signer_digest,
                source_digest=signer_digest, source_ref="refs/heads/main",
            )
    assets = _publish_subjects(
        directory, subjects=subjects, repository=repository, tag=tag,
        dev_sha=identity["dev_sha"], index=index,
    )
    return {
        **identity,
        "assets": [
            {"filename": name, "sha256": hashlib.sha256(raw).hexdigest(), "asset_id": assets[name]["id"]}
            for name, raw in sorted(subjects.items())
        ],
    }
