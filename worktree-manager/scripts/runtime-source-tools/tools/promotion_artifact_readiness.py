"""Publish and read back an immutable candidate set before enabling promotion merge."""
from __future__ import annotations

import hashlib
import json
from email.utils import parsedate_to_datetime
from pathlib import Path
import random
import re
import subprocess
import sys
import time
from typing import Any

import publish_python_artifacts as publisher
from artifact_attestation import _check
from artifact_release_discovery import read_release, tag_commit
from promotion_python_artifacts import INDEX_NAME, PromotionArtifactError
from promotion_release_evidence import EVIDENCE_PREFIXES, MAX_EVIDENCE_ASSETS, supplementary_evidence_asset

JsonObject = dict[str, Any]
_CREATE_BUDGET = 8 * 60


def _expected(directory: Path, index: JsonObject) -> dict[str, str]:
    return {
        INDEX_NAME: hashlib.sha256((directory / INDEX_NAME).read_bytes()).hexdigest(),
        **{entry["filename"]: entry["sha256"] for entry in index["artifacts"]},
    }


def _read_release(repository: str, tag: str) -> JsonObject | None:
    return read_release(repository, tag, runner=getattr(publisher, "_gh"))


def _assets(
    repository: str, release: JsonObject, expected: dict[str, str], *, pending_evidence: str | tuple[str, ...] = "",
) -> dict[str, JsonObject]:
    result = getattr(publisher, "_gh")(
        ["api", "--paginate", "--slurp",
         f"repos/{repository}/releases/{release['id']}/assets?per_page=100"],
        verification=True, timeout=120,
    )
    try:
        pages = json.loads(_check(result))
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise ValueError("invalid asset pages")
        assets: dict[str, JsonObject] = {}
        seen: set[str] = set()
        evidence_count = 0
        pending = (pending_evidence,) if isinstance(pending_evidence, str) and pending_evidence else pending_evidence
        if not set(pending) <= expected.keys():
            raise ValueError("pending evidence has no expected digest")
        for page in pages:
            for asset in page:
                name = asset["name"]
                if not isinstance(name, str) or name in seen:
                    raise ValueError("duplicate or invalid asset name")
                seen.add(name)
                if name.startswith(EVIDENCE_PREFIXES):
                    if not supplementary_evidence_asset(
                        asset, str(release["tag_name"]).removeprefix("python-artifacts-"),
                    ):
                        raise ValueError("invalid supplementary evidence asset")
                    evidence_count += 1
                    if evidence_count > MAX_EVIDENCE_ASSETS:
                        raise ValueError("too many supplementary evidence assets")
                    if name not in expected:
                        continue
                if (
                    name not in expected or name in assets
                    or asset.get("digest") != f"sha256:{expected[name]}"
                    or asset.get("state") != "uploaded"
                    or type(asset.get("id")) is not int or asset["id"] <= 0
                ):
                    raise ValueError("unexpected, incomplete or conflicting immutable asset")
                assets[name] = asset
        if evidence_count + len(set(pending) - seen) > MAX_EVIDENCE_ASSETS:
            raise ValueError("supplementary evidence capacity is exhausted")
        return assets
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise PromotionArtifactError(f"{release['tag_name']}: invalid readiness assets: {exc}") from exc


def _verify_downloads(
    repository: str, tag: str, assets: dict[str, JsonObject], expected: dict[str, str],
) -> None:
    if assets.keys() != expected.keys():
        raise PromotionArtifactError(f"{tag}: candidate artifact publication is incomplete")
    publisher.verify_asset_downloads(repository, [
        (f"{tag}/{name}", assets[name]["id"], digest) for name, digest in expected.items()
    ])


def _validated_set(
    directory: Path, *, candidate_commit: str, dev_head: str, repo: Path,
) -> tuple[str, str, dict[str, str], JsonObject]:
    index = publisher.validate_commit_artifacts(
        directory, commit=candidate_commit, dev_head=dev_head, repo=repo,
    )
    target = dev_head if index["schema_version"] == 2 else candidate_commit
    return f"python-artifacts-{target}", target, _expected(directory, index), index


def _throttle_delay(result: subprocess.CompletedProcess[str], now: float) -> tuple[str, float | None] | None:
    head = result.stdout.replace("\r\n", "\n").split("\n\n", 1)[0]
    lines = head.splitlines()
    status = re.match(r"^HTTP/[0-9.]+ (403|429)\b", lines[0]) if lines else None
    if status is None:
        return None
    headers = {}
    for line in lines[1:]:
        key, separator, value = line.partition(":")
        key = key.lower()
        if separator and key in {"retry-after", "x-ratelimit-remaining", "x-ratelimit-reset"}:
            headers[key] = value.strip() if key not in headers else ""
    remaining = headers.get("x-ratelimit-remaining")
    error = result.stderr.lower()
    secondary = "secondary rate limit" in error
    primary = "api rate limit exceeded" in error
    if status[1] != "429" and not (primary or secondary):
        return None
    retry = headers.get("retry-after", "")
    if re.fullmatch(r"[0-9]{1,9}", retry):
        return ("secondary" if secondary else "provider"), float(retry)
    if retry:
        try:
            return ("secondary" if secondary else "provider"), max(0.0, parsedate_to_datetime(retry).timestamp() - now)
        except (OverflowError, TypeError, ValueError):
            return ("secondary" if secondary else "provider"), None
    reset = headers.get("x-ratelimit-reset", "")
    if not secondary and remaining == "0" and re.fullmatch(r"[0-9]{1,11}", reset):
        return "primary quota", max(0.0, int(reset) - now)
    return ("secondary" if secondary else "provider"), None


def _create_candidate_release(repository: str, tag: str, source: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise PromotionArtifactError("invalid candidate release repository")
    if not re.fullmatch(r"[0-9a-f]{40}", source) or tag != f"python-artifacts-{source}":
        raise PromotionArtifactError("invalid candidate release owner")
    args = [
        "api", "--hostname", "github.com", "--include", "--method", "POST",
        f"repos/{repository}/releases",
        "--raw-field", f"tag_name={tag}",
        "--raw-field", f"target_commitish={source}",
        "--raw-field", f"name={tag}",
        "--field", "draft=false", "--field", "prerelease=true", "--raw-field", "make_latest=false",
        "--raw-field", "body=Attested candidate inputs, not a promoted source release or dependency-policy approval. "
        "Consume only after independently verifying the selected source and artifact provenance.",
    ]
    deadline = time.monotonic() + _CREATE_BUDGET

    def invoke(
        argv: list[str], *, verification: bool = False, binary: bool = False, timeout: float = 120,
    ) -> subprocess.CompletedProcess[Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise PromotionArtifactError(f"{tag}: candidate release create budget exhausted")
        call = getattr(publisher, "_gh")
        result: subprocess.CompletedProcess[Any] = call(
            argv, verification=verification, binary=binary, timeout=min(timeout, remaining),
        )
        return result

    result = invoke(args)
    if not result.returncode:
        return
    throttle = _throttle_delay(result, time.time())
    if throttle is None:
        raise PromotionArtifactError(f"{tag}: candidate release create failed: {result.stderr.strip()}")
    kind, delay = throttle
    if delay is None:
        raise PromotionArtifactError(f"{tag}: release creation hit {kind} throttling without a bounded reset")
    wait = delay + random.uniform(0.25, 1.0)
    if wait >= deadline - time.monotonic():
        raise PromotionArtifactError(f"{tag}: release creation hit {kind} throttling beyond the retry budget")
    time.sleep(wait)
    release = read_release(repository, tag, runner=invoke)
    target = tag_commit(repository, tag, runner=invoke)
    if (release is not None or target is not None) and target != source:
        raise PromotionArtifactError(f"{tag}: candidate release owner changed during quota backoff")
    if release is not None:
        return
    result = invoke(args)
    if result.returncode:
        raise PromotionArtifactError(f"{tag}: candidate release create failed after {kind} backoff: {result.stderr.strip()}")


def prepare_artifacts(
    directory: Path, *, repository: str, candidate_commit: str, dev_head: str, repo: Path,
) -> str:
    """Only a complete set readable with consumer authority authorizes merge."""
    tag, source, expected, _index = _validated_set(
        directory, candidate_commit=candidate_commit, dev_head=dev_head, repo=repo,
    )
    release = _read_release(repository, tag)
    target = publisher._tag_commit(repository, tag)
    if target is not None and target != source:
        raise PromotionArtifactError(f"{tag}: candidate tag points to a different commit")
    if release is None:
        _create_candidate_release(repository, tag, source)
        for delay in (0, 1, 2, 4, 8):
            if delay:
                time.sleep(delay)
            release = _read_release(repository, tag)
            target = publisher._tag_commit(repository, tag)
            if target is not None and target != source:
                raise PromotionArtifactError(f"{tag}: candidate tag points to a different commit")
            if release is not None and target == source:
                break
    if release is None or target != source:
        raise PromotionArtifactError(f"{tag}: candidate release/tag creation was not verified")
    assets = _assets(repository, release, expected)
    missing = [str(directory / name) for name in expected if name not in assets]
    if missing:
        try:
            _check(getattr(publisher, "_gh")([
                "release", "upload", tag, "--repo", repository, *missing,
            ], timeout=120))
        except subprocess.TimeoutExpired:
            print(f"{tag}: candidate asset upload timed out; verifying published bytes", file=sys.stderr)
        return verify_ready_artifacts(
            directory, repository=repository, candidate_commit=candidate_commit,
            dev_head=dev_head, repo=repo,
        )
    # A complete inventory requires no publication. Verify its bytes without reading it twice.
    _verify_downloads(repository, tag, assets, expected)
    current = _read_release(repository, tag)
    if current is None or current["id"] != release["id"]:
        raise PromotionArtifactError(f"{tag}: candidate release changed during raw readback")
    if publisher._tag_commit(repository, tag) != source:
        raise PromotionArtifactError(f"{tag}: candidate tag changed during raw readback")
    return tag


def verify_ready_artifacts(
    directory: Path, *, repository: str, candidate_commit: str, dev_head: str, repo: Path,
) -> str:
    """Read-only verification; never repair a readiness failure after source merge."""
    tag, _index = verify_ready_artifact_set(
        directory, repository=repository, candidate_commit=candidate_commit,
        dev_head=dev_head, repo=repo,
    )
    return tag


def verify_ready_artifact_set(
    directory: Path, *, repository: str, candidate_commit: str, dev_head: str, repo: Path,
) -> tuple[str, JsonObject]:
    """Return the source index only after candidate validation and complete raw readback."""
    tag, source, expected, index = _validated_set(
        directory, candidate_commit=candidate_commit, dev_head=dev_head, repo=repo,
    )
    release = _read_release(repository, tag)
    if release is None or publisher._tag_commit(repository, tag) != source:
        raise PromotionArtifactError(f"{tag}: candidate release is unavailable or misbound")
    _verify_downloads(repository, tag, _assets(repository, release, expected), expected)
    return tag, index
