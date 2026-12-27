"""Retain qualified unit evidence on its existing Dev-owned artifact release."""
from __future__ import annotations

import hashlib
import io
import json
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any
from urllib.parse import urlencode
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
_FRESH_RELEASE_SECONDS = 20 * 60
_STATUS = re.compile(r"^HTTP/[0-9.]+ ([0-9]{3})\b")
_RATE_LIMIT = re.compile(r"API rate limit|secondary rate limit", re.I)
_RETRY_AFTER = re.compile(r"(?im)^\s*retry-after:\s*([0-9]{1,2})\s*$")


def _upload_endpoint(repository: str, release: dict[str, Any]) -> str:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ValueError("invalid release evidence repository")
    release_id = release.get("id")
    if type(release_id) is not int or release_id <= 0:
        raise ValueError("invalid release evidence ID")
    endpoint = f"https://uploads.github.com/repos/{repository}/releases/{release_id}/assets"
    if release.get("upload_url") != endpoint + "{?name,label}":
        raise ValueError("release evidence upload URL does not match its repository and ID")
    return endpoint


def _fresh_release(release: dict[str, Any]) -> bool:
    value = release.get("published_at")
    if not isinstance(value, str):
        return False
    try:
        published = datetime.fromisoformat(value.replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - published).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= age <= _FRESH_RELEASE_SECONDS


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
    if any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", name) for name in subjects):
        raise ValueError("invalid supplementary asset name")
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
        endpoint = _upload_endpoint(repository, release)
        with tempfile.TemporaryDirectory(prefix="promotion-unit-evidence-") as temporary:
            for name in missing:
                (Path(temporary) / name).write_bytes(subjects[name])
            # Resolve gh through the publisher at call time: it is the seam tests replace.
            gh = getattr(publisher, "_gh")
            allow_retry = True
            while missing:
                deadline = time.monotonic() + _UPLOAD_TIMEOUT
                try:
                    for name in missing:
                        args = [
                            "api", "--hostname", "github.com", "--include", "--method", "POST",
                            "--header", "Content-Type: application/octet-stream",
                            "--input", str(Path(temporary) / name),
                            endpoint + "?" + urlencode({"name": name}),
                        ]
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(args, _UPLOAD_TIMEOUT)
                        upload = gh(args, timeout=remaining)
                        if upload.returncode:
                            break
                    else:
                        assets = readiness._assets(repository, release, expected)
                        break
                except subprocess.TimeoutExpired as error:
                    failure: Exception = error
                    delay = _UPLOAD_BACKOFF
                else:
                    failure = PromotionArtifactError(f"release evidence upload failed: {upload.stderr.strip()}")
                    headers = upload.stdout.partition("\r\n\r\n")[0].partition("\n\n")[0]
                    status_match = _STATUS.match(headers)
                    status = int(status_match[1]) if status_match else None
                    if status == 404 and _fresh_release(release):
                        delay = _UPLOAD_BACKOFF
                    elif status == 429 or status == 403 and _RATE_LIMIT.search(upload.stderr):
                        match = _RETRY_AFTER.search(headers)
                        delay = max(_UPLOAD_BACKOFF, int(match[1])) if match else 0
                    else:
                        raise failure
                if 0 < delay <= 15:
                    time.sleep(delay)
                # An upload can finish on the server after the client loses its response.
                fresh = readiness._read_release(repository, tag)
                if (
                    fresh is None or fresh["id"] != release["id"] or _upload_endpoint(repository, fresh) != endpoint
                    or publisher._tag_commit(repository, tag) != dev_sha
                ):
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
