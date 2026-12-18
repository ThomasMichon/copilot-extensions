"""Ed25519-signed approval/rollback envelopes, git-anchored manifest loading, and override evidence."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import os
import re
import subprocess
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .admission_policy import AdmissionDecision, AdmissionItem, evaluate_admission
from .planning import (
    IDENTIFIER,
    MAX_BYTES,
    MAX_ITEMS,
    PlanError,
    canonical,
    digest,
    identifier,
    integer,
    record,
)
from .role_bindings import fields, reference
from .suite_release import (
    VerifiedServiceArtifact,
    VerifiedSuiteRelease,
    validate_readiness_probe,
)

EXPLICIT_APPROVALS_SCHEMA = "fleet-manager.explicit-approvals"
EXPLICIT_APPROVALS_VERSION = 1
APPROVAL_SIGNING_DOMAIN = b"fleet-manager.explicit-approval-signature.v1\0"

ROLLBACK_APPROVAL_SCHEMA = "fleet-manager.release-rollback-approval"
ROLLBACK_APPROVAL_VERSION = 1
ROLLBACK_APPROVAL_SIGNING_DOMAIN = b"fleet-manager.release-rollback-approval.v1\0"

OVERRIDE_COMPAT_SCHEMA = "fleet-manager.override-compatibility"
OVERRIDE_COMPAT_VERSION = 1

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_IMAGE_DIGEST_RE = re.compile(r"^sha256:([0-9a-f]{64})\Z")
_HEX_REV_RE = re.compile(r"^[0-9a-fA-F]{7,64}\Z")
_REL_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*\Z")
_ZERO_SHA256 = "0" * 64
_GIT_REPO_ENV_VARS: frozenset[str] = frozenset({
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_PREFIX",
})


def _decode_b64_fixed(value: object, size: int, label: str) -> bytes:
    if not isinstance(value, str) or len(value) != 4 * ((size + 2) // 3):
        raise PlanError(f"invalid {label} base64 encoding")
    try:
        raw = base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error):
        raise PlanError(f"invalid {label} base64 encoding") from None
    if len(raw) != size or base64.b64encode(raw).decode("ascii") != value:
        raise PlanError(f"invalid {label} base64 encoding")
    return raw


def _validate_sha256_hex(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value) or value == _ZERO_SHA256:
        raise PlanError(f"{label} must be a non-zero lowercase 64-hex SHA-256")
    return value


def _resolve_approver_key(
    trusted_approver_keys: Mapping[str, str | bytes],
    approver_key_id: str,
) -> bytes:
    if not isinstance(trusted_approver_keys, Mapping) or not trusted_approver_keys:
        raise PlanError("trusted_approver_keys must be a non-empty mapping")
    if approver_key_id not in trusted_approver_keys:
        raise PlanError("approval approver_key_id is not trusted")
    raw = trusted_approver_keys[approver_key_id]
    if isinstance(raw, bytes):
        if len(raw) != 32:
            raise PlanError("trusted Ed25519 approver public key must be 32 bytes")
        return raw
    return _decode_b64_fixed(raw, 32, "Ed25519 approver public key")


def _sign_envelope(
    unsigned: Mapping[str, Any],
    *,
    domain: bytes,
    approver_key_id: str,
    private_key_bytes: bytes,
) -> dict[str, Any]:
    key_id = reference(approver_key_id, "approver_key_id")
    if not isinstance(private_key_bytes, bytes) or len(private_key_bytes) != 32:
        raise PlanError("Ed25519 private key must be 32 raw bytes")
    unsigned_bytes = canonical(unsigned)
    payload_sha256 = hashlib.sha256(unsigned_bytes).hexdigest()
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise PlanError("Ed25519 signing requires the cryptography package") from exc
    sig_bytes = Ed25519PrivateKey.from_private_bytes(private_key_bytes).sign(
        domain + unsigned_bytes
    )
    signed = copy.deepcopy(dict(unsigned))
    signed["signature"] = {
        "algorithm": "ed25519",
        "approver_key_id": key_id,
        "payload_sha256": payload_sha256,
        "value": base64.b64encode(sig_bytes).decode("ascii"),
    }
    canonical(signed)
    return signed


def _verify_envelope_signature(
    raw: Mapping[str, Any],
    *,
    domain: bytes,
    trusted_approver_keys: Mapping[str, str | bytes],
    label: str,
) -> str:
    if "signature" not in raw:
        raise PlanError(f"{label} is unsigned; Ed25519 signature is required")
    sig = fields(
        raw["signature"],
        {"algorithm", "approver_key_id", "payload_sha256", "value"},
    )
    if sig["algorithm"] != "ed25519":
        raise PlanError(f"unsupported {label} signature algorithm")
    approver_key_id = reference(sig["approver_key_id"], f"{label}.signature.approver_key_id")
    declared_sha = _validate_sha256_hex(sig["payload_sha256"], f"{label}.signature.payload_sha256")
    sig_bytes = _decode_b64_fixed(sig["value"], 64, f"{label} Ed25519 signature")

    unsigned = {k: v for k, v in raw.items() if k != "signature"}
    unsigned_bytes = canonical(unsigned)
    actual_sha = hashlib.sha256(unsigned_bytes).hexdigest()
    if actual_sha != declared_sha:
        raise PlanError(f"{label} payload_sha256 does not match signed body")

    public_key_bytes = _resolve_approver_key(trusted_approver_keys, approver_key_id)
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise PlanError("Ed25519 verification requires the cryptography package") from exc
    try:
        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(
            sig_bytes, domain + unsigned_bytes
        )
    except InvalidSignature:
        raise PlanError(f"{label} Ed25519 signature verification failed") from None
    except UnsupportedAlgorithm:
        raise PlanError(f"{label} Ed25519 signature verification is unsupported") from None
    return approver_key_id


def sign_explicit_approval(
    *,
    previous_digest: str | None,
    candidate_digest: str,
    source_revision: str,
    approved_items: list[Mapping[str, Any]],
    approver_key_id: str,
    private_key_bytes: bytes,
    approved_by: str | None = None,
    comment: str | None = None,
) -> dict[str, Any]:
    """Build and Ed25519-sign an explicit admission approval bound to previous & candidate digests."""
    if previous_digest is not None:
        _validate_sha256_hex(previous_digest, "previous_digest")
    _validate_sha256_hex(candidate_digest, "candidate_digest")
    if not isinstance(source_revision, str) or not _HEX_REV_RE.fullmatch(source_revision):
        raise PlanError("source_revision must be a hex git revision")
    if not isinstance(approved_items, list) or not approved_items or len(approved_items) > MAX_ITEMS:
        raise PlanError("approved_items must be a non-empty bounded list")

    normalized_items: list[dict[str, Any]] = []
    for item in approved_items:
        entry = fields(item, {"kind", "name", "action", "reasons"})
        kind = reference(entry["kind"], "approved_items.kind")
        name = reference(entry["name"], "approved_items.name")
        action = reference(entry["action"], "approved_items.action")
        raw_reasons = entry["reasons"]
        if not isinstance(raw_reasons, list) or not raw_reasons or len(raw_reasons) > 32:
            raise PlanError("approved_items.reasons must be a non-empty bounded list")
        reasons = sorted({reference(r, "approved_items.reasons[]") for r in raw_reasons})
        normalized_items.append(
            {"kind": kind, "name": name, "action": action, "reasons": reasons}
        )
    normalized_items.sort(key=lambda x: (x["kind"], x["name"], x["action"], tuple(x["reasons"])))

    body: dict[str, Any] = {
        "schema": EXPLICIT_APPROVALS_SCHEMA,
        "version": EXPLICIT_APPROVALS_VERSION,
        "previous_digest": previous_digest,
        "candidate_digest": candidate_digest,
        "source_revision": source_revision.lower(),
        "approved_items": normalized_items,
    }
    if approved_by is not None:
        body["approved_by"] = reference(approved_by, "approved_by")
    if comment is not None:
        if not isinstance(comment, str) or len(comment) > 512:
            raise PlanError("comment must be a bounded string")
        body["comment"] = comment
    return _sign_envelope(
        body,
        domain=APPROVAL_SIGNING_DOMAIN,
        approver_key_id=approver_key_id,
        private_key_bytes=private_key_bytes,
    )


def verify_signed_approval(
    raw: object,
    *,
    trusted_approver_keys: Mapping[str, str | bytes],
    expected_previous_digest: str | None,
    expected_candidate_digest: str,
    expected_source_revision: str,
) -> tuple[str, set[tuple[str, str, str, tuple[str, ...]]]]:
    """Verify Ed25519-signed explicit approval bound to BOTH previous_digest & candidate_digest."""
    canonical(raw)
    record(
        raw,
        EXPLICIT_APPROVALS_SCHEMA,
        {"previous_digest", "candidate_digest", "source_revision", "approved_items", "signature"},
        {"approved_by", "comment"},
    )
    assert isinstance(raw, dict)
    approver_key_id = _verify_envelope_signature(
        raw,
        domain=APPROVAL_SIGNING_DOMAIN,
        trusted_approver_keys=trusted_approver_keys,
        label="explicit approvals",
    )
    if raw["previous_digest"] != expected_previous_digest:
        raise PlanError("explicit approvals previous_digest mismatch")
    if raw["candidate_digest"] != expected_candidate_digest:
        raise PlanError("explicit approvals candidate_digest mismatch")
    if str(raw["source_revision"]).lower() != expected_source_revision.lower():
        raise PlanError("explicit approvals source_revision mismatch")

    raw_items = raw["approved_items"]
    if not isinstance(raw_items, list) or not raw_items or len(raw_items) > MAX_ITEMS:
        raise PlanError("explicit approvals approved_items must be a non-empty bounded list")
    approved: set[tuple[str, str, str, tuple[str, ...]]] = set()
    for item in raw_items:
        entry = fields(item, {"kind", "name", "action", "reasons"})
        kind = reference(entry["kind"], "approved_items.kind")
        name = reference(entry["name"], "approved_items.name")
        action = reference(entry["action"], "approved_items.action")
        raw_reasons = entry["reasons"]
        if not isinstance(raw_reasons, list) or not raw_reasons or len(raw_reasons) > 32:
            raise PlanError("approved_items.reasons must be a non-empty bounded list")
        reasons = tuple(sorted(reference(r, "approved_items.reasons[]") for r in raw_reasons))
        approved.add((kind, name, action, reasons))
    return approver_key_id, approved


def sign_rollback_approval(
    *,
    from_release_sha256: str,
    to_release_sha256: str,
    source_revision: str,
    reason: str,
    approver_key_id: str,
    private_key_bytes: bytes,
    approved_by: str | None = None,
) -> dict[str, Any]:
    """Build and Ed25519-sign a release rollback approval bound to (from_release_sha256, to_release_sha256)."""
    from_sha = _validate_sha256_hex(from_release_sha256, "from_release_sha256")
    to_sha = _validate_sha256_hex(to_release_sha256, "to_release_sha256")
    if from_sha == to_sha:
        raise PlanError("rollback approval requires distinct from_release_sha256 and to_release_sha256")
    if not isinstance(source_revision, str) or not _HEX_REV_RE.fullmatch(source_revision):
        raise PlanError("source_revision must be a hex git revision")
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
        raise PlanError("rollback approval reason must be a non-empty bounded string")
    body: dict[str, Any] = {
        "schema": ROLLBACK_APPROVAL_SCHEMA,
        "version": ROLLBACK_APPROVAL_VERSION,
        "from_release_sha256": from_sha,
        "to_release_sha256": to_sha,
        "source_revision": source_revision.lower(),
        "reason": reason.strip(),
    }
    if approved_by is not None:
        body["approved_by"] = reference(approved_by, "approved_by")
    return _sign_envelope(
        body,
        domain=ROLLBACK_APPROVAL_SIGNING_DOMAIN,
        approver_key_id=approver_key_id,
        private_key_bytes=private_key_bytes,
    )


def verify_signed_rollback_approval(
    raw: object,
    *,
    trusted_approver_keys: Mapping[str, str | bytes],
    expected_from_release_sha256: str,
    expected_to_release_sha256: str,
    expected_source_revision: str,
) -> str:
    """Verify an Ed25519-signed release rollback approval bound to exact release digests."""
    canonical(raw)
    record(
        raw,
        ROLLBACK_APPROVAL_SCHEMA,
        {"from_release_sha256", "to_release_sha256", "source_revision", "reason", "signature"},
        {"approved_by"},
    )
    assert isinstance(raw, dict)
    approver_key_id = _verify_envelope_signature(
        raw,
        domain=ROLLBACK_APPROVAL_SIGNING_DOMAIN,
        trusted_approver_keys=trusted_approver_keys,
        label="release rollback approval",
    )
    if raw["from_release_sha256"] != expected_from_release_sha256:
        raise PlanError("release rollback approval from_release_sha256 mismatch")
    if raw["to_release_sha256"] != expected_to_release_sha256:
        raise PlanError("release rollback approval to_release_sha256 mismatch")
    if str(raw["source_revision"]).lower() != expected_source_revision.lower():
        raise PlanError("release rollback approval source_revision mismatch")
    reason = raw["reason"]
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 512:
        raise PlanError("release rollback approval reason must be a non-empty bounded string")
    return approver_key_id


@dataclass(frozen=True)
class OverrideCompatibilityEvidence:
    """Digest-bound state compatibility evidence for an explicit image override."""

    image_digest: str
    state_schema_version: int
    compatible_from: int
    service_ref: str | None = None
    readiness_probe: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.image_digest, str):
            raise PlanError("override_compatibility image_digest must be a sha256:<64-hex> digest")
        match = _IMAGE_DIGEST_RE.fullmatch(self.image_digest)
        if match is None or match.group(1) == _ZERO_SHA256:
            raise PlanError("override_compatibility image_digest must be a non-zero sha256:<64-hex> digest")
        integer(self.state_schema_version, "override state_schema_version", minimum=1, maximum=65535)
        integer(self.compatible_from, "override compatible_from", minimum=1, maximum=self.state_schema_version)
        if self.service_ref is not None and (
            not isinstance(self.service_ref, str) or not _REL_PATH_RE.fullmatch(self.service_ref)
        ):
            raise PlanError("override_compatibility service_ref must be a normalized path")
        if self.readiness_probe is not None:
            object.__setattr__(
                self, "readiness_probe",
                validate_readiness_probe(self.readiness_probe, "override_compatibility.readiness_probe"),
            )

    @classmethod
    def from_dict(cls, raw: object, *, expected_digest: str | None = None) -> OverrideCompatibilityEvidence:
        canonical(raw)
        entry = fields(
            raw, {"image_digest", "state_schema_version", "compatible_from"}, {"service_ref", "readiness_probe"}
        )
        img_digest = entry["image_digest"]
        if not isinstance(img_digest, str):
            raise PlanError("override_compatibility image_digest must be a string")
        if expected_digest is not None and img_digest != expected_digest:
            raise PlanError("override_compatibility image_digest does not match map key")
        schema_ver, compat_from = entry["state_schema_version"], entry["compatible_from"]
        integer(schema_ver, "override state_schema_version", minimum=1, maximum=65535)
        assert isinstance(schema_ver, int) and not isinstance(schema_ver, bool)
        integer(compat_from, "override compatible_from", minimum=1, maximum=schema_ver)
        assert isinstance(compat_from, int) and not isinstance(compat_from, bool)
        raw_ref = entry.get("service_ref")
        if raw_ref is not None and not isinstance(raw_ref, str):
            raise PlanError("override_compatibility service_ref must be a normalized path")
        raw_probe = entry.get("readiness_probe")
        probe = validate_readiness_probe(raw_probe, "override_compatibility.readiness_probe") if raw_probe is not None else None
        return cls(
            image_digest=img_digest, state_schema_version=schema_ver, compatible_from=compat_from,
            service_ref=raw_ref, readiness_probe=probe,
        )


def parse_override_compatibility(raw: object) -> dict[str, OverrideCompatibilityEvidence]:
    """Parse and validate digest-bound override compatibility evidence map (digest -> evidence)."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise PlanError("override_compatibility must be a mapping")
    if "entries" in raw and raw.get("schema") == OVERRIDE_COMPAT_SCHEMA:
        canonical(raw)
        record(raw, OVERRIDE_COMPAT_SCHEMA, {"entries"})
        entries_obj = raw["entries"]
        if not isinstance(entries_obj, Mapping) or len(entries_obj) > MAX_ITEMS:
            raise PlanError("override_compatibility.entries must be a bounded mapping")
        source_map: Mapping[str, Any] = entries_obj
    else:
        if len(raw) > MAX_ITEMS:
            raise PlanError("override_compatibility exceeds item limit")
        source_map = raw

    parsed: dict[str, OverrideCompatibilityEvidence] = {}
    for key, val in source_map.items():
        if not isinstance(key, str):
            raise PlanError("override_compatibility key must be an @sha256 digest string")
        match = _IMAGE_DIGEST_RE.fullmatch(key)
        if match is None or match.group(1) == _ZERO_SHA256:
            raise PlanError("override_compatibility key must be a non-zero sha256:<64-hex> digest")
        if isinstance(val, OverrideCompatibilityEvidence):
            if val.image_digest != key:
                raise PlanError("override_compatibility evidence image_digest does not match key")
            parsed[key] = OverrideCompatibilityEvidence(
                image_digest=val.image_digest, state_schema_version=val.state_schema_version,
                compatible_from=val.compatible_from, service_ref=val.service_ref,
                readiness_probe=copy.deepcopy(val.readiness_probe),
            )
            continue
        parsed[key] = OverrideCompatibilityEvidence.from_dict(val, expected_digest=key)
    return parsed


def load_git_anchored_manifest(
    repo_path: Path,
    *,
    revision: str,
    manifest_path: str,
) -> tuple[bytes, str]:
    """Read manifest bytes directly from a reviewed git commit in a knowledge repository."""
    if not isinstance(revision, str) or not _HEX_REV_RE.fullmatch(revision):
        raise PlanError("manifest revision must be a 7..64-character hex git commit SHA")
    if (
        not isinstance(manifest_path, str)
        or not _REL_PATH_RE.fullmatch(manifest_path)
        or ".." in manifest_path.split("/")
    ):
        raise PlanError("manifest_path must be a normalized repository-relative path")
    resolved_repo = Path(repo_path).resolve()
    if not resolved_repo.is_dir():
        raise PlanError("knowledge repository directory does not exist")
    clean_env = {
        key: value for key, value in os.environ.items() if key.upper() not in _GIT_REPO_ENV_VARS
    }
    rev_proc = subprocess.run(
        ["git", "-C", str(resolved_repo), "rev-parse", "--verify", f"{revision}^{{commit}}"],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
        env=clean_env,
    )
    if rev_proc.returncode != 0:
        raise PlanError("manifest revision could not be resolved in knowledge repository")
    commit_sha = rev_proc.stdout.strip().lower()
    if not _HEX_REV_RE.fullmatch(commit_sha):
        raise PlanError("resolved manifest revision is not a valid hex git commit SHA")
    show_proc = subprocess.run(
        ["git", "-C", str(resolved_repo), "show", f"{commit_sha}:{manifest_path}"],
        capture_output=True,
        timeout=15,
        check=False,
        env=clean_env,
    )
    if show_proc.returncode != 0:
        raise PlanError("manifest path could not be read at reviewed revision")
    if len(show_proc.stdout) > MAX_BYTES:
        raise PlanError("git-anchored manifest exceeds byte limit")
    return show_proc.stdout, commit_sha


CONFIG_MOUNTS: tuple[dict[str, Any], ...] = ({"path": "/config", "read_only": True},)


def normalize_external_exposure(service: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize service + gateway external-exposure settings for digests and adapters."""
    gw = service.get("gateway")
    gw_ext = bool(gw.get("external_exposure", False)) if isinstance(gw, Mapping) else False
    raw_ext = service.get("external_exposure")
    if isinstance(raw_ext, Mapping):
        enabled = bool(raw_ext.get("enabled", False)) or gw_ext
        raw_ports = raw_ext.get("ports", ())
        ports = sorted({int(p) for p in raw_ports}) if isinstance(raw_ports, (list, tuple)) else []
        raw_host = raw_ext.get("hostname")
        hostname = str(raw_host) if isinstance(raw_host, str) and raw_host else None
    else:
        enabled = gw_ext
        ports = []
        hostname = None
    return {
        "enabled": enabled,
        "gateway_external": gw_ext,
        "ports": ports,
        "hostname": hostname,
    }


def normalize_secret_bindings(service: Mapping[str, Any]) -> dict[str, str]:
    """Return canonical sorted mapping of logical secret names to vault:// references."""
    raw = service.get("secrets")
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(key): str(uri)
        for key, uri in sorted(raw.items())
        if isinstance(key, str) and isinstance(uri, str)
    }


def normalize_credential_bindings(service: Mapping[str, Any]) -> dict[str, Any]:
    """Return canonical non-secret credential reference bindings without plaintext material."""
    raw = service.get("credentials")
    if not isinstance(raw, Mapping):
        return {}
    result: dict[str, Any] = {}
    gvb = raw.get("gatewayVaultBinding")
    if isinstance(gvb, str) and gvb:
        result["gatewayVaultBinding"] = gvb
    for field_name in ("secretRef", "tokenRef"):
        val = raw.get(field_name)
        if isinstance(val, str) and val:
            result[field_name] = val
    raw_refs = raw.get("vaultRefs")
    if isinstance(raw_refs, Mapping):
        normalized_refs = {
            str(k): str(v)
            for k, v in sorted(raw_refs.items())
            if isinstance(k, str) and isinstance(v, str)
        }
        if normalized_refs:
            result["vaultRefs"] = normalized_refs
    raw_scopes = raw.get("scopes")
    if isinstance(raw_scopes, (list, tuple)):
        scopes = sorted({str(s) for s in raw_scopes if isinstance(s, str) and s})
        if scopes:
            result["scopes"] = scopes
    return result


SUPPORTED_GATEWAY_CONDUIT_VERSIONS: frozenset[int] = frozenset({1, 2})
SUPPORTED_API_RANGE: tuple[int, int] = (1, 1)


@dataclass(frozen=True)
class PreflightServicePlan:
    """Validated pre-mutation plan for one desired service deployment."""

    service_name: str
    service_ref: str
    machine: str
    image: str
    image_digest: str
    state_schema: int
    compatible_from: int
    readiness_probe: dict[str, Any] | None
    slot: str
    path_prefix: str
    external_exposure: dict[str, Any]
    vault_grants: tuple[str, ...]
    volumes: tuple[dict[str, Any], ...]
    config: dict[str, Any]
    resources: dict[str, Any]
    desired_digest: str
    secret_bindings: dict[str, str] = field(default_factory=dict)
    credential_bindings: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()
    api_min: int = 1
    api_max: int = 1
    gateway_conduit_version: int = 1


def topological_service_order(service_deployments: Mapping[str, Mapping[str, Any]]) -> list[str]:
    ordered: list[str] = []
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visited:
            return
        visited.add(name)
        for dep in service_deployments[name].get("depends_on", ()):
            visit(str(dep))
        ordered.append(name)

    for svc_name in sorted(service_deployments):
        visit(svc_name)
    return ordered


def vault_grants_for_service(service: Mapping[str, Any]) -> tuple[str, ...]:
    grants: set[str] = set()
    secrets = service.get("secrets")
    if isinstance(secrets, Mapping):
        for uri in secrets.values():
            if isinstance(uri, str):
                grants.add(uri)
    creds = service.get("credentials")
    if isinstance(creds, Mapping):
        for key in ("secretRef", "tokenRef"):
            val = creds.get(key)
            if isinstance(val, str):
                grants.add(val)
        vault_refs = creds.get("vaultRefs")
        if isinstance(vault_refs, Mapping):
            for uri in vault_refs.values():
                if isinstance(uri, str):
                    grants.add(uri)
        scopes = creds.get("scopes")
        if isinstance(scopes, list):
            for scope in scopes:
                if isinstance(scope, str):
                    grants.add(f"scope:{scope}")
    return tuple(sorted(grants))


def preflight_service(
    service_name: str,
    service: Mapping[str, Any],
    *,
    verified_release: VerifiedSuiteRelease,
    override_compat: Mapping[str, OverrideCompatibilityEvidence],
) -> PreflightServicePlan:
    """Resolve and validate artifact + digest-bound override compatibility BEFORE any mutation."""
    service_ref = str(service["service_ref"])
    machine = str(service["placement"]["machine"])
    artifact: VerifiedServiceArtifact | None = verified_release.service_for_ref(service_ref)
    override_image = service.get("image")

    if override_image is not None:
        image = str(override_image)
        if "@" not in image:
            raise PlanError(f"explicit image override for '{service_name}' must be @sha256 pinned")
        image_digest = image.split("@", 1)[1]
        if image_digest == "sha256:" + ("0" * 64):
            raise PlanError(f"explicit image override for '{service_name}' cannot use all-zero digest")
        if artifact is not None and artifact.image_digest == image_digest:
            schema_ver = artifact.state_schema_version
            compat_from = artifact.compatible_from
            probe = copy.deepcopy(artifact.readiness_probe)
        else:
            ev = override_compat.get(image_digest)
            if ev is None:
                raise PlanError(
                    f"explicit image override for '{service_name}' ({image_digest}) requires "
                    "digest-bound state compatibility evidence matching that exact @sha256 digest"
                )
            if ev.service_ref is not None and ev.service_ref != service_ref:
                raise PlanError(
                    f"override compatibility service_ref mismatch for '{service_name}'"
                )
            schema_ver = ev.state_schema_version
            compat_from = ev.compatible_from
            probe = copy.deepcopy(ev.readiness_probe)
    else:
        if artifact is None:
            raise PlanError(f"serviceRef '{service_ref}' is not present in verified suite-release")
        image = artifact.image
        image_digest = artifact.image_digest
        schema_ver = artifact.state_schema_version
        compat_from = artifact.compatible_from
        probe = copy.deepcopy(artifact.readiness_probe)

    api_min = artifact.api_min if artifact is not None else 1
    api_max = artifact.api_max if artifact is not None else 1
    gateway_conduit_version = artifact.gateway_conduit_version if artifact is not None else 1

    if probe is not None:
        probe = validate_readiness_probe(probe, f"service '{service_name}' readiness_probe")

    gw = service.get("gateway")
    slot = (
        str(gw["slot"])
        if isinstance(gw, Mapping)
        else bounded_derived_id("slot", service_name, raw=f"{service_name}-slot", suffix="slot")
    )
    path_prefix = str(gw["path_prefix"]) if isinstance(gw, Mapping) else f"/{service_name}"
    external_exposure = normalize_external_exposure(service)
    vault_grants = vault_grants_for_service(service)
    secret_bindings = normalize_secret_bindings(service)
    credential_bindings = normalize_credential_bindings(service)
    depends_on = tuple(sorted(str(dep) for dep in service.get("depends_on", ())))
    volumes = tuple(copy.deepcopy(v) for v in service["storage"]["volumes"])
    config = copy.deepcopy(dict(service.get("config", {})))
    resources = copy.deepcopy(dict(service["resources"]))
    desired_payload: dict[str, Any] = {
        "service_name": service_name,
        "service_ref": service_ref,
        "machine": machine,
        "image": image,
        "image_digest": image_digest,
        "suite_release_sha256": verified_release.document_sha256,
        "state_schema_version": schema_ver,
        "compatible_from": compat_from,
        "api_min": api_min,
        "api_max": api_max,
        "gateway_conduit_version": gateway_conduit_version,
        "readiness_probe": copy.deepcopy(probe),
        "slot": slot,
        "path_prefix": path_prefix,
        "external_exposure": external_exposure,
        "vault_grants": list(vault_grants),
        "secret_bindings": secret_bindings,
        "credential_bindings": credential_bindings,
        "depends_on": list(depends_on),
        "config": config,
        "config_mounts": list(CONFIG_MOUNTS),
        "volumes": list(volumes),
        "resources": resources,
        "disable_auto_update": True,
    }
    desired_digest = digest(desired_payload)
    # Validate all derived identifiers before any Gateway or Komodo effects.
    identifier(machine, "service placement machine")
    identifier(slot, "service gateway slot")
    identifier(physical_resource_id(machine, service_name), "physical resource id")
    identifier(candidate_staging_key(service_name, generation=1, desired_digest=desired_digest), "candidate staging key")
    identifier(converge_operation_id(service_name, generation=1, deployment_digest=desired_digest), "convergence operation id")
    identifier(delete_operation_id(service_name, generation=1, deployment_digest=desired_digest), "delete operation id")
    identifier(candidate_workload_id(service_name, generation=1, slot_label="slot-a"), "candidate workload id")
    plan = PreflightServicePlan(
        service_name=service_name,
        service_ref=service_ref,
        machine=machine,
        image=image,
        image_digest=image_digest,
        state_schema=schema_ver,
        compatible_from=compat_from,
        readiness_probe=probe,
        slot=slot,
        path_prefix=path_prefix,
        external_exposure=external_exposure,
        vault_grants=vault_grants,
        volumes=volumes,
        config=config,
        resources=resources,
        desired_digest=desired_digest,
        secret_bindings=secret_bindings,
        credential_bindings=credential_bindings,
        depends_on=depends_on,
        api_min=api_min,
        api_max=api_max,
        gateway_conduit_version=gateway_conduit_version,
    )
    from .reconciler_staging import preflight_service_journal_evidence

    preflight_service_journal_evidence(plan, verified_release=verified_release)
    return plan


def validate_protocol_compatibility(
    preflight_plans: Mapping[str, PreflightServicePlan],
    *,
    supported_gateway_conduit_versions: Collection[int] = SUPPORTED_GATEWAY_CONDUIT_VERSIONS,
    supported_api_range: tuple[int, int] = SUPPORTED_API_RANGE,
) -> None:
    """Validate artifact API ranges and gateway_conduit_version against peers BEFORE any mutation."""
    sup_min, sup_max = supported_api_range
    for svc_name, plan in sorted(preflight_plans.items()):
        if plan.gateway_conduit_version not in supported_gateway_conduit_versions:
            raise PlanError(
                f"service '{svc_name}' requires unsupported gateway_conduit_version "
                f"{plan.gateway_conduit_version}"
            )
        if max(plan.api_min, sup_min) > min(plan.api_max, sup_max):
            raise PlanError(
                f"service '{svc_name}' API range [{plan.api_min}, {plan.api_max}] "
                f"does not overlap supported peer API range [{sup_min}, {sup_max}]"
            )
        for dep_name in plan.depends_on:
            dep = preflight_plans.get(dep_name)
            if dep is not None and max(plan.api_min, dep.api_min) > min(plan.api_max, dep.api_max):
                raise PlanError(
                    f"service '{svc_name}' API range [{plan.api_min}, {plan.api_max}] "
                    f"does not overlap dependency '{dep_name}' API range [{dep.api_min}, {dep.api_max}]"
                )


def bounded_derived_id(
    prefix: str,
    *parts: str,
    raw: str | None = None,
    suffix: str = "",
    max_len: int = 128,
) -> str:
    """Return a deterministic, collision-resistant, IDENTIFIER-valid string of <= max_len chars."""
    if raw is not None and len(raw) <= max_len and IDENTIFIER.fullmatch(raw):
        return raw
    canonical_hash = digest([prefix, suffix, *parts])[:32]
    clean_prefix = re.sub(r"[^A-Za-z0-9_.-]+", "-", prefix).strip("._-") or "id"
    if not clean_prefix[0].isalnum():
        clean_prefix = f"x{clean_prefix}"
    tail = f"-h{canonical_hash}"
    if suffix:
        clean_suffix = re.sub(r"[^A-Za-z0-9_.-]+", "-", suffix).strip("._-")
        if clean_suffix:
            tail = f"{tail}-{clean_suffix}"
    if len(clean_prefix) + len(tail) > max_len:
        clean_prefix = clean_prefix[: max(1, max_len - len(tail))]
    budget = max_len - len(clean_prefix) - len(tail)
    raw_label = "-".join(p for p in parts if p)
    clean_label = re.sub(r"[^A-Za-z0-9_.-]+", "-", raw_label).strip("._-")
    if budget >= 2 and clean_label:
        snippet = clean_label[: budget - 1].rstrip("._-")
        candidate = f"{clean_prefix}-{snippet}{tail}" if snippet else f"{clean_prefix}{tail}"
    else:
        candidate = f"{clean_prefix}{tail}"
    identifier(candidate, f"{prefix} derived id")
    return candidate


def physical_resource_id(machine: str, service_name: str) -> str:
    resource = bounded_derived_id(
        "res",
        machine,
        service_name,
        raw=f"{machine}.{service_name}-stack",
        suffix="stack",
    )
    identifier(resource, "physical resource id")
    return resource


def converge_operation_id(
    service_name: str,
    *,
    generation: int,
    deployment_digest: str,
) -> str:
    op_id = bounded_derived_id(
        "reconcile",
        service_name,
        f"g{generation}",
        deployment_digest,
        raw=f"reconcile-{service_name}-g{generation}-{deployment_digest[:12]}",
    )
    identifier(op_id, "convergence operation id")
    return op_id


def delete_operation_id(
    service_name: str,
    *,
    generation: int,
    deployment_digest: str,
) -> str:
    op_id = bounded_derived_id(
        "delete",
        service_name,
        f"g{generation}",
        deployment_digest,
        raw=f"delete-{service_name}-g{generation}-{deployment_digest[:12]}",
    )
    identifier(op_id, "delete operation id")
    return op_id


def candidate_staging_key(
    service_name: str,
    *,
    generation: int,
    desired_digest: str,
) -> str:
    """Return a deterministic bounded idempotency key for Step A candidate route staging."""
    key = bounded_derived_id(
        "route",
        service_name,
        f"gen-{generation}",
        desired_digest,
        raw=f"route-{service_name}-gen-{generation}-{desired_digest[:12]}",
    )
    identifier(key, "candidate staging key")
    return key


def candidate_workload_id(
    service_name: str,
    *,
    generation: int,
    slot_label: str,
) -> str:
    wid = bounded_derived_id(
        "wl",
        service_name,
        f"gen-{generation}",
        raw=f"{service_name}-gen-{generation}-{slot_label}",
        suffix=slot_label,
    )
    identifier(wid, "candidate workload id")
    return wid


def fallback_stack_id(workload_id: str) -> str:
    sid = bounded_derived_id(
        "stack",
        workload_id,
        raw=f"stack-{workload_id}",
    )
    identifier(sid, "stack id")
    return sid


@dataclass(frozen=True)
class AdmissionTransitionResult:
    """Result of standing-policy + Ed25519-signed explicit-approval admission gate."""

    admitted: bool
    decision: AdmissionDecision
    approved_explicitly: bool
    unapproved_items: tuple[AdmissionItem, ...]
    approver_key_id: str | None = None


def admit_manifest_transition(
    previous: Mapping[str, object] | None,
    candidate: Mapping[str, object],
    *,
    source_revision: str,
    source_dirty: bool = False,
    explicit_approvals: Mapping[str, object] | None = None,
    trusted_approver_keys: Mapping[str, str | bytes] | None = None,
) -> AdmissionTransitionResult:
    """Run standing-policy admission; fail closed unless elevated items have Ed25519-signed approval."""
    decision = evaluate_admission(
        previous,
        candidate,
        source_revision=source_revision,
        source_dirty=source_dirty,
    )
    if decision.standing_admitted:
        return AdmissionTransitionResult(
            admitted=True,
            decision=decision,
            approved_explicitly=False,
            unapproved_items=(),
        )
    if explicit_approvals is None:
        return AdmissionTransitionResult(
            admitted=False,
            decision=decision,
            approved_explicitly=False,
            unapproved_items=decision.requires_explicit_approval,
        )
    if not trusted_approver_keys:
        raise PlanError("trusted_approver_keys are required to verify signed explicit approvals")
    approver_key_id, approved_keys = verify_signed_approval(
        explicit_approvals,
        trusted_approver_keys=trusted_approver_keys,
        expected_previous_digest=decision.previous_digest,
        expected_candidate_digest=decision.candidate_digest,
        expected_source_revision=decision.source_revision,
    )
    missing: list[AdmissionItem] = []
    for item in decision.requires_explicit_approval:
        key = (item.kind, item.name, item.action, tuple(sorted(item.reasons)))
        if key not in approved_keys:
            missing.append(item)
    if missing:
        return AdmissionTransitionResult(
            admitted=False,
            decision=decision,
            approved_explicitly=False,
            unapproved_items=tuple(missing),
        )
    return AdmissionTransitionResult(
        admitted=True,
        decision=decision,
        approved_explicitly=True,
        unapproved_items=(),
        approver_key_id=approver_key_id,
    )
