#!/usr/bin/env python3
"""Discover service-contract.json specs, plan Podman/Buildah OCI builds, and emit signed suite-release."""

from __future__ import annotations

import argparse
import base64
import importlib
import json
import re
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REGISTRY = "ghcr.io/copilot-extensions"
DEFAULT_ENGINE = "podman"

_PINNED_IMAGE_RE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9._-]+)?@sha256:([0-9a-f]{64})\Z"
)
_SHA256_DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})\Z")
_GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")
_ZERO_SHA256 = "0" * 64
_ZERO_COMMIT = "0" * 40


def _load_suite_release_module() -> Any:
    fleet_src = str(REPO_ROOT / "fleet-manager" / "src")
    if fleet_src not in sys.path:
        sys.path.insert(0, fleet_src)
    return importlib.import_module("fleet_manager.suite_release")


def validate_pinned_base_image(image: str, *, label: str = "python_base") -> str:
    """Require a real immutable @sha256 base image digest; reject all-zero placeholders."""
    match = _PINNED_IMAGE_RE.fullmatch(image)
    if match is None or match.group(1) == _ZERO_SHA256:
        raise ValueError(
            f"{label} must be pinned with a real non-zero @sha256:<64-hex> digest"
        )
    return image


def validate_git_commit(git_commit: str) -> str:
    if not _GIT_COMMIT_RE.fullmatch(git_commit) or git_commit == _ZERO_COMMIT:
        raise ValueError("--git-commit must be a real non-zero 40-character lowercase hex SHA")
    return git_commit


def validate_pushed_digest(digest_val: str, *, label: str) -> str:
    match = _SHA256_DIGEST_RE.fullmatch(digest_val.strip())
    if match is None or match.group(1) == _ZERO_SHA256:
        raise ValueError(
            f"verified pushed digest for {label} must be a real non-zero sha256:<64-hex>"
        )
    return digest_val.strip()


def load_base_images(
    *,
    python_base: str | None,
    base_config: Path | None,
) -> tuple[str | None, dict[str, str]]:
    """Resolve pinned base image digests from CLI --python-base and/or --base-config JSON."""
    default_base: str | None = None
    per_service: dict[str, str] = {}
    if base_config is not None:
        raw = json.loads(base_config.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("--base-config must contain a JSON object")
        if "python_base" in raw:
            if not isinstance(raw["python_base"], str):
                raise ValueError("--base-config python_base must be a string")
            default_base = validate_pinned_base_image(raw["python_base"], label="base_config.python_base")
        if "python_bases" in raw:
            raw_map = raw["python_bases"]
            if not isinstance(raw_map, dict):
                raise ValueError("--base-config python_bases must be a mapping")
            for k, v in raw_map.items():
                if not isinstance(v, str):
                    raise ValueError(f"--base-config python_bases[{k}] must be a string")
                per_service[str(k)] = validate_pinned_base_image(v, label=f"python_bases[{k}]")
    if python_base is not None:
        default_base = validate_pinned_base_image(python_base, label="--python-base")
    if default_base is None and not per_service:
        raise ValueError(
            "real pinned base image digest is required via --python-base or --base-config"
        )
    return default_base, per_service


def load_verified_pushed_digests(
    *,
    contracts: dict[str, dict[str, Any]],
    digests_file: Path | None,
    digest_dir: Path | None,
) -> dict[str, str]:
    """Load real pushed image digests from --digests-file or --digest-dir (podman/buildah --digestfile)."""
    raw_map: dict[str, str] = {}
    if digests_file is not None:
        loaded = json.loads(digests_file.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("--digests-file must contain a JSON object")
        for key, value in loaded.items():
            if not isinstance(value, str):
                raise ValueError(f"digest for {key} must be a string")
            raw_map[str(key)] = value
    if digest_dir is not None:
        if not digest_dir.is_dir():
            raise ValueError("--digest-dir must be an existing directory")
        for service_ref in sorted(contracts):
            service_id = str(contracts[service_ref]["contract"]["service_id"])
            digest_file = digest_dir / f"{service_id}.digest"
            if digest_file.is_file():
                raw_map[service_id] = digest_file.read_text(encoding="utf-8").strip()

    resolved: dict[str, str] = {}
    for service_ref in sorted(contracts):
        service_id = str(contracts[service_ref]["contract"]["service_id"])
        candidate = raw_map.get(service_ref) or raw_map.get(service_id)
        if candidate is None:
            raise ValueError(
                f"missing verified pushed digest for {service_ref} ({service_id}); "
                "supply real push output via --digests-file or --digest-dir"
            )
        resolved[service_ref] = validate_pushed_digest(candidate, label=f"{service_ref} ({service_id})")
    return resolved


def build_oci_commands(
    contracts: dict[str, dict[str, Any]],
    *,
    registry: str = DEFAULT_REGISTRY,
    tag: str,
    git_commit: str,
    python_base: str | None = None,
    per_service_bases: dict[str, str] | None = None,
    engine: str = DEFAULT_ENGINE,
    digest_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Generate deterministic Podman/Buildah OCI build and digest-push commands for every service."""
    if engine not in ("podman", "buildah"):
        raise ValueError("engine must be 'podman' or 'buildah'")
    commit = validate_git_commit(git_commit)
    if python_base is not None:
        validate_pinned_base_image(python_base, label="python_base")
    overrides = dict(per_service_bases or {})
    for key, val in overrides.items():
        validate_pinned_base_image(val, label=f"per_service_bases[{key}]")

    plan: list[dict[str, Any]] = []
    for service_ref in sorted(contracts):
        entry = contracts[service_ref]
        contract = entry["contract"]
        service_id = str(contract["service_id"])
        resolved_base = overrides.get(service_ref) or overrides.get(service_id) or python_base
        if resolved_base is None:
            raise ValueError(f"missing pinned base image digest for {service_ref} ({service_id})")
        image_ref = f"{registry.rstrip('/')}/{service_id}:{tag}"
        containerfile = str(contract["containerfile"])
        context_dir = str(contract["context_dir"])
        if engine == "podman":
            build_cmd = [
                "podman",
                "build",
                "--format",
                "oci",
                "--file",
                containerfile,
                "--build-arg",
                f"PYTHON_BASE={resolved_base}",
                "--build-arg",
                f"SOURCE_COMMIT={commit}",
                "--tag",
                image_ref,
                context_dir,
            ]
            push_cmd = ["podman", "push"]
            if digest_dir is not None:
                push_cmd.extend(["--digestfile", str(digest_dir / f"{service_id}.digest")])
            push_cmd.append(image_ref)
        else:
            build_cmd = [
                "buildah",
                "bud",
                "--format",
                "oci",
                "--file",
                containerfile,
                "--build-arg",
                f"PYTHON_BASE={resolved_base}",
                "--build-arg",
                f"SOURCE_COMMIT={commit}",
                "--tag",
                image_ref,
                context_dir,
            ]
            push_cmd = ["buildah", "push"]
            if digest_dir is not None:
                push_cmd.extend(["--digestfile", str(digest_dir / f"{service_id}.digest")])
            push_cmd.append(image_ref)
        plan.append(
            {
                "service_ref": service_ref,
                "service_id": service_id,
                "domain": contract["domain"],
                "template_id": contract["template_id"],
                "containerfile": containerfile,
                "context_dir": context_dir,
                "python_base": resolved_base,
                "contract_sha256": entry["contract_sha256"],
                "readiness_probe": contract["readiness_probe"],
                "target_image": image_ref,
                "build_command": build_cmd,
                "push_command": push_cmd,
            }
        )
    return plan


def assemble_suite_release(
    *,
    repo_root: Path,
    release_id: str,
    git_commit: str,
    published_at: int,
    service_digests: dict[str, str],
    registry: str = DEFAULT_REGISTRY,
    key_id: str | None = None,
    private_key_bytes: bytes | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Assemble (and optionally Ed25519-sign + lock) suite-release.json from discovered contracts."""
    commit = validate_git_commit(git_commit)
    sr = _load_suite_release_module()
    contracts = sr.discover_service_contracts(repo_root)
    host_apps = sr.resolve_host_app_versions(repo_root)

    services_payload: dict[str, dict[str, Any]] = {}
    for service_ref in sorted(contracts):
        entry = contracts[service_ref]
        contract = entry["contract"]
        service_id = str(contract["service_id"])
        raw_digest = service_digests.get(service_ref) or service_digests.get(service_id)
        if not isinstance(raw_digest, str):
            raise ValueError(f"missing verified pushed sha256 digest for {service_ref} ({service_id})")
        digest_val = validate_pushed_digest(raw_digest, label=f"{service_ref} ({service_id})")
        image_repo = f"{registry.rstrip('/')}/{service_id}"
        services_payload[service_ref] = {
            "service_id": service_id,
            "domain": contract["domain"],
            "template_id": contract["template_id"],
            "image": f"{image_repo}@{digest_val}",
            "service_contract_sha256": entry["contract_sha256"],
            "protocol_versions": contract["protocol_versions"],
            "state_schema_version": contract["state_compatibility"]["schema_version"],
            "compatible_from": contract["state_compatibility"]["compatible_from"],
            "readiness_probe": contract["readiness_probe"],
        }

    release_doc: dict[str, Any] = sr.build_suite_release_document(
        release_id=release_id,
        git_commit=commit,
        published_at=published_at,
        host_apps=host_apps,
        services=services_payload,
    )
    if private_key_bytes is None:
        return release_doc, None
    if not key_id:
        raise ValueError("--key-id is required when --signing-key is supplied")
    signed_doc: dict[str, Any] = sr.sign_suite_release(
        release_doc,
        key_id=key_id,
        private_key_bytes=private_key_bytes,
    )
    # Derive public key from private key to emit verified suite-release.lock.json.
    ed_mod: Any = importlib.import_module("cryptography.hazmat.primitives.asymmetric.ed25519")
    ser_mod: Any = importlib.import_module("cryptography.hazmat.primitives.serialization")
    pub_bytes: bytes = ed_mod.Ed25519PrivateKey.from_private_bytes(
        private_key_bytes
    ).public_key().public_bytes(
        encoding=ser_mod.Encoding.Raw,
        format=ser_mod.PublicFormat.Raw,
    )
    verified = sr.verify_suite_release(
        signed_doc,
        trusted_public_keys={key_id: pub_bytes},
    )
    lock_doc: dict[str, Any] = sr.build_suite_release_lock(verified)
    return signed_doc, lock_doc


def _load_private_key_bytes(path: Path) -> bytes:
    raw = path.read_bytes()
    if len(raw) == 32:
        return raw
    text = raw.decode("utf-8").strip()
    decoded = base64.b64decode(text, validate=True)
    if len(decoded) != 32:
        raise ValueError("signing key must be 32 raw bytes or base64-encoded 32 bytes")
    return decoded


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=REPO_ROOT)
    parser.add_argument("--release-id", required=True)
    parser.add_argument("--git-commit", required=True)
    parser.add_argument("--registry", default=DEFAULT_REGISTRY)
    parser.add_argument(
        "--python-base",
        help="Real pinned base image digest (e.g. docker.io/library/python:3.12-slim@sha256:...)",
    )
    parser.add_argument(
        "--base-config",
        type=Path,
        help="JSON config containing pinned python_base and/or per-service python_bases digests",
    )
    parser.add_argument("--engine", choices=("podman", "buildah"), default=DEFAULT_ENGINE)
    parser.add_argument(
        "--digests-file",
        type=Path,
        help="JSON map of service_ref/service_id -> verified pushed sha256:...",
    )
    parser.add_argument(
        "--digest-dir",
        type=Path,
        help="Directory containing <service_id>.digest files emitted by podman/buildah push --digestfile",
    )
    parser.add_argument("--signing-key", type=Path, help="Raw 32-byte or base64 Ed25519 private key file")
    parser.add_argument("--key-id", default="suite-release-ci")
    parser.add_argument("--output-release", type=Path, help="Write suite-release.json to path")
    parser.add_argument("--output-lock", type=Path, help="Write suite-release.lock.json to path")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print deterministic build plan JSON only; forbids signing or writing release/lock files",
    )
    args = parser.parse_args(argv)

    commit = validate_git_commit(args.git_commit)
    default_base, per_service_bases = load_base_images(
        python_base=args.python_base,
        base_config=args.base_config,
    )

    if args.dry_run and (
        args.signing_key is not None
        or args.output_release is not None
        or args.output_lock is not None
    ):
        raise ValueError(
            "--dry-run prints the build plan only and strictly forbids signing or writing "
            "suite-release.json / suite-release.lock.json from unbuilt digests"
        )

    sr = _load_suite_release_module()
    repo_root = args.repo_root.resolve()
    contracts = sr.discover_service_contracts(repo_root)
    host_apps = sr.resolve_host_app_versions(repo_root)
    oci_plan = build_oci_commands(
        contracts,
        registry=args.registry,
        tag=args.release_id,
        git_commit=commit,
        python_base=default_base,
        per_service_bases=per_service_bases,
        engine=args.engine,
        digest_dir=args.digest_dir,
    )

    output: dict[str, Any] = {
        "schema": "fleet-manager.suite-oci-build-plan",
        "version": 1,
        "dry_run": bool(args.dry_run),
        "engine": args.engine,
        "release_id": args.release_id,
        "git_commit": commit,
        "host_apps": host_apps,
        "services": oci_plan,
    }

    if not args.dry_run and (
        args.digests_file is not None
        or args.digest_dir is not None
        or args.output_release is not None
        or args.output_lock is not None
        or args.signing_key is not None
    ):
        if args.digests_file is None and args.digest_dir is None:
            raise ValueError(
                "verified pushed digests via --digests-file or --digest-dir are required "
                "before assembling or signing suite-release.json"
            )
        service_digests = load_verified_pushed_digests(
            contracts=contracts,
            digests_file=args.digests_file,
            digest_dir=args.digest_dir,
        )
        priv_bytes = _load_private_key_bytes(args.signing_key) if args.signing_key is not None else None
        release_doc, lock_doc = assemble_suite_release(
            repo_root=repo_root,
            release_id=args.release_id,
            git_commit=commit,
            published_at=int(time.time()),
            service_digests=service_digests,
            registry=args.registry,
            key_id=args.key_id,
            private_key_bytes=priv_bytes,
        )
        output["suite_release"] = release_doc
        if lock_doc is not None:
            output["suite_release_lock"] = lock_doc
        if args.output_release is not None:
            args.output_release.write_text(
                json.dumps(release_doc, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
        if args.output_lock is not None:
            if lock_doc is None:
                raise ValueError("--output-lock requires --signing-key to emit a verified lock")
            args.output_lock.write_text(
                json.dumps(lock_doc, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )

    print(json.dumps(output, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
