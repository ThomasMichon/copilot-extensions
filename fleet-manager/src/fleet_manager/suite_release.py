"""Signed OCI suite release manifests, service-contract validation, and release locks."""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .loadout_templates import BUILTIN_SERVICE_TEMPLATE_IDS, SERVICE_REF_TO_TEMPLATE_ID
from .manifest_parser import validate_immutable_image
from .planning import (
    MAX_BYTES,
    MAX_ITEMS,
    PlanError,
    boolean,
    canonical,
    decode,
    digest,
    identifier,
    integer,
    record,
)
from .role_bindings import fields, reference

SERVICE_CONTRACT_SCHEMA = "copilot-extensions.service-contract/v1"
SUITE_RELEASE_SCHEMA = "fleet-manager.suite-release"
SUITE_RELEASE_VERSION = 1
SUITE_RELEASE_LOCK_SCHEMA = "fleet-manager.suite-release-lock"
SUITE_RELEASE_LOCK_VERSION = 1
SUITE_RELEASE_SIGNING_DOMAIN = b"fleet-manager.suite-release-signature.v1\0"

DEFAULT_SERVICE_CONTRACT_PATHS: tuple[str, ...] = (
    "services/dispatch/service-contract.json",
    "services/pr/service-contract.json",
    "services/index/service-contract.json",
    "services/chat/service-contract.json",
    "services/ssh/service-contract.json",
    "fleet-manager/containers/gateway/service-contract.json",
)

DEFAULT_HOST_APP_PYPROJECT_PATHS: dict[str, str] = {
    "fleet-manager": "fleet-manager/pyproject.toml",
    "worktree-manager": "worktree-manager/pyproject.toml",
    "agent-vault": "plugins/agent-vault/pyproject.toml",
    "agent-pull-requests": "plugins/agent-pull-requests/pyproject.toml",
    "agent-dispatch": "plugins/agent-dispatch/pyproject.toml",
    "agent-index": "plugins/agent-index/pyproject.toml",
    "agent-chat-service": "services/chat/pyproject.toml",
    "agent-ssh": "plugins/agent-ssh/pyproject.toml",
}

_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}\Z")
_REL_PATH_RE = re.compile(r"^(?:\.|[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)\Z")
_HEALTH_PATH_RE = re.compile(r"^/[A-Za-z0-9._~/-]{0,127}\Z")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
_IMAGE_NAME_RE = re.compile(
    r"^(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)?[a-z0-9][a-z0-9._/-]{0,254}\Z"
)
_PYPROJECT_VERSION_RE = re.compile(r'^\s*version\s*=\s*"([^"]+)"\s*$', re.MULTILINE)


@dataclass(frozen=True)
class VerifiedServiceArtifact:
    """Immutable verified OCI artifact binding for one suite service."""

    service_ref: str
    service_id: str
    domain: str
    template_id: str
    image: str
    image_digest: str
    service_contract_sha256: str
    api_min: int
    api_max: int
    gateway_conduit_version: int
    state_schema_version: int
    compatible_from: int
    readiness_probe: dict[str, Any] | None = None


@dataclass(frozen=True)
class VerifiedSuiteRelease:
    """Cryptographically verified suite-release.json tied to immutable digests."""

    release_id: str
    git_commit: str
    published_at: int
    payload_sha256: str
    document_sha256: str
    signer_key_id: str
    host_apps: dict[str, dict[str, str]]
    services: dict[str, VerifiedServiceArtifact]
    raw: dict[str, Any]

    def service_for_ref(self, service_ref: str) -> VerifiedServiceArtifact | None:
        if service_ref in self.services:
            return self.services[service_ref]
        if service_ref == "services/pull-requests" and "services/pr" in self.services:
            return self.services["services/pr"]
        if service_ref == "services/pr" and "services/pull-requests" in self.services:
            return self.services["services/pull-requests"]
        return None


_ZERO_SHA256 = "0" * 64
_ZERO_COMMIT = "0" * 40


def _validate_sha256(value: object, label: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value) or value == _ZERO_SHA256:
        raise PlanError(f"{label} must be a non-zero lowercase 64-hex SHA-256")
    return value


def normalize_release_lock_digest(value: object, label: str = "Fleet.spec.releaseLock") -> str:
    """Normalize and validate an exact suite_release_sha256 content-digest pin."""
    if not isinstance(value, str):
        raise PlanError(f"{label} must pin exact suite_release_sha256 content digest")
    raw_hex = value[len("sha256:"):] if value.startswith("sha256:") else value
    if not _SHA256_RE.fullmatch(raw_hex) or raw_hex == _ZERO_SHA256:
        raise PlanError(
            f"{label} must pin exact suite_release_sha256 content digest "
            "(display release_id alone is rejected)"
        )
    return raw_hex


def _validate_git_commit(value: object, label: str = "git_commit") -> str:
    if not isinstance(value, str) or not _GIT_COMMIT_RE.fullmatch(value) or value == _ZERO_COMMIT:
        raise PlanError(f"{label} must be a non-zero 40-character lowercase hex git commit SHA")
    return value


def _validate_rel_path(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 256
        or not _REL_PATH_RE.fullmatch(value)
        or ".." in value.split("/")
    ):
        raise PlanError(f"{label} must be a normalized repository-relative path")
    return value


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


def _validate_protocol_versions(raw: object, label: str) -> dict[str, Any]:
    block = fields(raw, {"api", "gateway_conduit"})
    api = fields(block["api"], {"min", "max"})
    integer(api["min"], f"{label}.api.min", minimum=1, maximum=65535)
    min_ver = api["min"]
    assert isinstance(min_ver, int) and not isinstance(min_ver, bool)
    integer(api["max"], f"{label}.api.max", minimum=min_ver, maximum=65535)
    max_ver = api["max"]
    assert isinstance(max_ver, int) and not isinstance(max_ver, bool)
    integer(block["gateway_conduit"], f"{label}.gateway_conduit", minimum=1, maximum=65535)
    conduit_ver = block["gateway_conduit"]
    assert isinstance(conduit_ver, int) and not isinstance(conduit_ver, bool)
    return {
        "api": {"min": min_ver, "max": max_ver},
        "gateway_conduit": conduit_ver,
    }


def _validate_readiness_probe(
    raw: object,
    label: str,
    *,
    default_port: int | None = None,
    health_path: str | None = None,
) -> dict[str, Any]:
    probe = fields(
        raw,
        {
            "type",
            "auth_required",
            "interval_seconds",
            "timeout_seconds",
            "start_period_seconds",
            "retries",
        },
        {"scheme", "port", "path", "command", "credential_source"},
    )
    probe_type = probe["type"]
    if probe_type not in ("http", "tcp", "exec"):
        raise PlanError(f"{label}.type must be one of http, tcp, exec")
    boolean(probe["auth_required"], f"{label}.auth_required")
    interval_raw = probe["interval_seconds"]
    timeout_raw = probe["timeout_seconds"]
    start_raw = probe["start_period_seconds"]
    retries_raw = probe["retries"]
    integer(interval_raw, f"{label}.interval_seconds", minimum=1, maximum=3600)
    integer(timeout_raw, f"{label}.timeout_seconds", minimum=1, maximum=300)
    integer(start_raw, f"{label}.start_period_seconds", minimum=0, maximum=3600)
    integer(retries_raw, f"{label}.retries", minimum=1, maximum=100)
    assert isinstance(interval_raw, int) and not isinstance(interval_raw, bool)
    assert isinstance(timeout_raw, int) and not isinstance(timeout_raw, bool)
    assert isinstance(start_raw, int) and not isinstance(start_raw, bool)
    assert isinstance(retries_raw, int) and not isinstance(retries_raw, bool)
    result: dict[str, Any] = {
        "type": probe_type,
        "auth_required": bool(probe["auth_required"]),
        "interval_seconds": interval_raw,
        "timeout_seconds": timeout_raw,
        "start_period_seconds": start_raw,
        "retries": retries_raw,
    }
    if "port" in probe:
        port_raw = probe["port"]
        integer(port_raw, f"{label}.port", minimum=1, maximum=65535)
        assert isinstance(port_raw, int) and not isinstance(port_raw, bool)
        if default_port is not None and port_raw != default_port:
            raise PlanError(f"{label}.port must match default_port")
        result["port"] = port_raw
    if "path" in probe:
        path_val = probe["path"]
        if not isinstance(path_val, str) or not _HEALTH_PATH_RE.fullmatch(path_val):
            raise PlanError(f"{label}.path must be a normalized URL path")
        if health_path is not None and path_val != health_path:
            raise PlanError(f"{label}.path must match health_path")
        result["path"] = path_val
    if "scheme" in probe:
        scheme_val = probe["scheme"]
        if scheme_val not in ("http", "https"):
            raise PlanError(f"{label}.scheme must be http or https")
        result["scheme"] = scheme_val
    if "command" in probe:
        raw_cmd = probe["command"]
        if not isinstance(raw_cmd, list) or not raw_cmd or len(raw_cmd) > 32:
            raise PlanError(f"{label}.command must be a non-empty bounded argv list")
        cmd: list[str] = []
        for token in raw_cmd:
            if not isinstance(token, str) or not token or len(token) > 512:
                raise PlanError(f"{label}.command entries must be non-empty bounded strings")
            cmd.append(token)
        result["command"] = cmd
    if "credential_source" in probe:
        cred = fields(probe["credential_source"], {"kind", "name"})
        cred_kind = cred["kind"]
        if cred_kind not in ("env", "file", "vault_grant"):
            raise PlanError(f"{label}.credential_source.kind must be env, file, or vault_grant")
        cred_name = cred["name"]
        if (
            not isinstance(cred_name, str)
            or not cred_name
            or len(cred_name) > 256
            or any(ch.isspace() for ch in cred_name)
        ):
            raise PlanError(f"{label}.credential_source.name must be a non-empty bounded reference")
        if not result["auth_required"]:
            raise PlanError(f"{label}.credential_source requires auth_required=true")
        result["credential_source"] = {"kind": cred_kind, "name": cred_name}

    if probe_type == "http":
        if "scheme" not in result or "port" not in result or "path" not in result:
            raise PlanError(f"{label} http probe requires scheme, port, and path")
        if result["auth_required"] and "credential_source" not in result:
            raise PlanError(f"{label} authenticated http probe requires credential_source")
    elif probe_type == "tcp":
        if "port" not in result:
            raise PlanError(f"{label} tcp probe requires port")
    elif probe_type == "exec":
        if "command" not in result:
            raise PlanError(f"{label} exec probe requires command")
    return result


def validate_service_contract(raw: object) -> dict[str, Any]:
    """Validate a standardized copilot-extensions.service-contract/v1 document."""
    canonical(raw)
    entry = fields(
        raw,
        {
            "schema",
            "service_id",
            "domain",
            "template_id",
            "service_ref",
            "image_name",
            "containerfile",
            "context_dir",
            "default_port",
            "health_path",
            "readiness_probe",
            "config_mount",
            "state_mount",
            "requires_gateway_conduit",
            "requires_vault_client",
            "non_root_uid",
            "protocol_versions",
            "state_compatibility",
        },
    )
    if entry["schema"] != SERVICE_CONTRACT_SCHEMA:
        raise PlanError("unsupported service-contract schema")
    service_id = reference(entry["service_id"], "service_id")
    domain = reference(entry["domain"], "domain")
    template_id = reference(entry["template_id"], "template_id")
    if template_id not in BUILTIN_SERVICE_TEMPLATE_IDS:
        raise PlanError("service-contract template_id is not a registered built-in template")
    service_ref = _validate_rel_path(entry["service_ref"], "service_ref")
    expected_template = SERVICE_REF_TO_TEMPLATE_ID.get(service_ref)
    if expected_template != template_id:
        raise PlanError("service-contract service_ref does not match template_id")
    image_name = entry["image_name"]
    if not isinstance(image_name, str) or not _IMAGE_NAME_RE.fullmatch(image_name):
        raise PlanError("service-contract image_name must be a valid OCI repository name")
    containerfile = _validate_rel_path(entry["containerfile"], "containerfile")
    context_dir = _validate_rel_path(entry["context_dir"], "context_dir")
    default_port_raw = entry["default_port"]
    default_port: int | None
    if default_port_raw is None:
        default_port = None
    else:
        integer(default_port_raw, "default_port", minimum=1, maximum=65535)
        assert isinstance(default_port_raw, int) and not isinstance(default_port_raw, bool)
        default_port = default_port_raw
    health_path_raw = entry["health_path"]
    health_path: str | None
    if health_path_raw is None:
        health_path = None
    elif not isinstance(health_path_raw, str) or not _HEALTH_PATH_RE.fullmatch(health_path_raw):
        raise PlanError("service-contract health_path must be a normalized URL path or null")
    else:
        health_path = health_path_raw
    readiness_probe = _validate_readiness_probe(
        entry["readiness_probe"],
        "readiness_probe",
        default_port=default_port,
        health_path=health_path,
    )
    if default_port is None and readiness_probe["type"] != "exec":
        raise PlanError("service-contract with default_port=null requires an exec readiness_probe")
    if health_path is None and readiness_probe["type"] == "http":
        raise PlanError("service-contract http readiness_probe requires non-null health_path")
    config_mount = fields(entry["config_mount"], {"path", "read_only"})
    if config_mount["path"] != "/config" or config_mount["read_only"] is not True:
        raise PlanError("service-contract config_mount must be /config read-only")
    state_mount = fields(entry["state_mount"], {"path", "read_only"})
    if state_mount["path"] != "/state" or state_mount["read_only"] is not False:
        raise PlanError("service-contract state_mount must be /state read-write")
    boolean(entry["requires_gateway_conduit"], "requires_gateway_conduit")
    boolean(entry["requires_vault_client"], "requires_vault_client")
    integer(entry["non_root_uid"], "non_root_uid", minimum=1, maximum=2147483647)
    non_root_uid = entry["non_root_uid"]
    assert isinstance(non_root_uid, int) and not isinstance(non_root_uid, bool)
    protocol_versions = _validate_protocol_versions(
        entry["protocol_versions"], "protocol_versions"
    )
    state_compat = fields(
        entry["state_compatibility"],
        {"schema_version", "compatible_from", "retention_policy"},
    )
    integer(state_compat["schema_version"], "state_compatibility.schema_version", minimum=1, maximum=65535)
    schema_version = state_compat["schema_version"]
    assert isinstance(schema_version, int) and not isinstance(schema_version, bool)
    integer(
        state_compat["compatible_from"],
        "state_compatibility.compatible_from",
        minimum=1,
        maximum=schema_version,
    )
    compatible_from = state_compat["compatible_from"]
    assert isinstance(compatible_from, int) and not isinstance(compatible_from, bool)
    if state_compat["retention_policy"] != "preserve-on-delete":
        raise PlanError("service-contract retention_policy must be preserve-on-delete")

    return {
        "schema": SERVICE_CONTRACT_SCHEMA,
        "service_id": service_id,
        "domain": domain,
        "template_id": template_id,
        "service_ref": service_ref,
        "image_name": image_name,
        "containerfile": containerfile,
        "context_dir": context_dir,
        "default_port": default_port,
        "health_path": health_path,
        "readiness_probe": readiness_probe,
        "config_mount": {"path": "/config", "read_only": True},
        "state_mount": {"path": "/state", "read_only": False},
        "requires_gateway_conduit": bool(entry["requires_gateway_conduit"]),
        "requires_vault_client": bool(entry["requires_vault_client"]),
        "non_root_uid": non_root_uid,
        "protocol_versions": protocol_versions,
        "state_compatibility": {
            "schema_version": schema_version,
            "compatible_from": compatible_from,
            "retention_policy": "preserve-on-delete",
        },
    }


def load_service_contract(path: Path) -> tuple[dict[str, Any], str]:
    """Read, validate, and hash a service-contract.json file."""
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise PlanError(f"service-contract file could not be read: {path.name}") from exc
    if len(raw_bytes) > MAX_BYTES:
        raise PlanError("service-contract exceeds byte limit")
    parsed = decode(raw_bytes)
    validated = validate_service_contract(parsed)
    return validated, digest(validated)


def discover_service_contracts(
    repo_root: Path,
    *,
    contract_paths: tuple[str, ...] = DEFAULT_SERVICE_CONTRACT_PATHS,
) -> dict[str, dict[str, Any]]:
    """Load and validate all suite service contracts and verify each Containerfile exists."""
    discovered: dict[str, dict[str, Any]] = {}
    seen_ids: set[str] = set()
    for rel_path in contract_paths:
        contract_file = repo_root / Path(rel_path)
        contract, contract_sha256 = load_service_contract(contract_file)
        containerfile_path = repo_root / Path(str(contract["containerfile"]))
        if not containerfile_path.is_file():
            raise PlanError(f"service-contract containerfile missing: {contract['containerfile']}")
        service_ref = str(contract["service_ref"])
        service_id = str(contract["service_id"])
        if service_ref in discovered or service_id in seen_ids:
            raise PlanError("duplicate service-contract registration")
        seen_ids.add(service_id)
        discovered[service_ref] = {
            "contract": contract,
            "contract_path": rel_path,
            "contract_sha256": contract_sha256,
        }
    return discovered


def resolve_host_app_versions(
    repo_root: Path,
    *,
    app_paths: Mapping[str, str] = DEFAULT_HOST_APP_PYPROJECT_PATHS,
) -> dict[str, dict[str, str]]:
    """Resolve active host application wheel versions from repository pyproject.toml files."""
    resolved: dict[str, dict[str, str]] = {}
    for app_name in sorted(app_paths):
        identifier(app_name, "host app name")
        rel_path = _validate_rel_path(app_paths[app_name], "host app source_path")
        pyproject = repo_root / Path(rel_path)
        try:
            text = pyproject.read_text(encoding="utf-8")
        except OSError as exc:
            raise PlanError(f"host app pyproject.toml unavailable for {app_name}") from exc
        match = _PYPROJECT_VERSION_RE.search(text)
        if match is None or not _VERSION_RE.fullmatch(match.group(1)):
            raise PlanError(f"host app version missing or invalid in {rel_path}")
        resolved[app_name] = {
            "version": match.group(1),
            "source_path": rel_path,
        }
    return resolved


def generate_ed25519_keypair() -> tuple[bytes, bytes, str]:
    """Generate a fresh Ed25519 keypair: (private_32_bytes, public_32_bytes, public_b64)."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise PlanError("Ed25519 signing requires the cryptography package") from exc
    private_key = Ed25519PrivateKey.generate()
    private_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PrivateFormat.Raw,
        encryption_algorithm=serialization.NoEncryption(),
    )
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.Raw,
        format=serialization.PublicFormat.Raw,
    )
    return private_bytes, public_bytes, base64.b64encode(public_bytes).decode("ascii")


def _validate_host_apps(raw: object) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict) or not raw or len(raw) > MAX_ITEMS:
        raise PlanError("suite-release host_apps must be a non-empty bounded mapping")
    result: dict[str, dict[str, str]] = {}
    for app_name in sorted(raw):
        identifier(app_name, "host_apps key")
        entry = fields(raw[app_name], {"version", "source_path"})
        version = entry["version"]
        if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
            raise PlanError(f"host_apps[{app_name}].version is invalid")
        source_path = _validate_rel_path(entry["source_path"], f"host_apps[{app_name}].source_path")
        result[app_name] = {"version": version, "source_path": source_path}
    return result


def _validate_release_services(raw: object) -> dict[str, VerifiedServiceArtifact]:
    if not isinstance(raw, dict) or not raw or len(raw) > MAX_ITEMS:
        raise PlanError("suite-release services must be a non-empty bounded mapping")
    parsed: dict[str, VerifiedServiceArtifact] = {}
    seen_ids: set[str] = set()
    for service_ref in sorted(raw):
        norm_ref = _validate_rel_path(service_ref, "services key")
        entry = fields(
            raw[service_ref],
            {
                "service_id",
                "domain",
                "template_id",
                "image",
                "service_contract_sha256",
                "protocol_versions",
                "state_schema_version",
                "compatible_from",
            },
            {"readiness_probe"},
        )
        service_id = reference(entry["service_id"], "service_id")
        if service_id in seen_ids:
            raise PlanError("duplicate service_id in suite-release")
        seen_ids.add(service_id)
        domain = reference(entry["domain"], "domain")
        template_id = reference(entry["template_id"], "template_id")
        if template_id not in BUILTIN_SERVICE_TEMPLATE_IDS:
            raise PlanError("suite-release service template_id is unsupported")
        if SERVICE_REF_TO_TEMPLATE_ID.get(norm_ref) != template_id:
            raise PlanError("suite-release service_ref does not match template_id")
        image = validate_immutable_image(entry["image"], f"services[{norm_ref}].image")
        image_digest = image.split("@", 1)[1]
        if image_digest == f"sha256:{_ZERO_SHA256}":
            raise PlanError(f"services[{norm_ref}].image cannot use an all-zero placeholder digest")
        contract_sha = _validate_sha256(
            entry["service_contract_sha256"], f"services[{norm_ref}].service_contract_sha256"
        )
        proto = _validate_protocol_versions(
            entry["protocol_versions"], f"services[{norm_ref}].protocol_versions"
        )
        integer(entry["state_schema_version"], "state_schema_version", minimum=1, maximum=65535)
        schema_ver = entry["state_schema_version"]
        assert isinstance(schema_ver, int) and not isinstance(schema_ver, bool)
        integer(
            entry["compatible_from"],
            "compatible_from",
            minimum=1,
            maximum=schema_ver,
        )
        compat_from = entry["compatible_from"]
        assert isinstance(compat_from, int) and not isinstance(compat_from, bool)
        probe = (
            _validate_readiness_probe(
                entry["readiness_probe"], f"services[{norm_ref}].readiness_probe"
            )
            if "readiness_probe" in entry and entry["readiness_probe"] is not None
            else None
        )
        parsed[norm_ref] = VerifiedServiceArtifact(
            service_ref=norm_ref,
            service_id=service_id,
            domain=domain,
            template_id=template_id,
            image=image,
            image_digest=image_digest,
            service_contract_sha256=contract_sha,
            api_min=int(proto["api"]["min"]),
            api_max=int(proto["api"]["max"]),
            gateway_conduit_version=int(proto["gateway_conduit"]),
            state_schema_version=schema_ver,
            compatible_from=compat_from,
            readiness_probe=probe,
        )
    return parsed


def build_suite_release_document(
    *,
    release_id: str,
    git_commit: str,
    published_at: int,
    host_apps: Mapping[str, Mapping[str, str]],
    services: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Construct and validate a canonical unsigned fleet-manager.suite-release v1 document."""
    identifier(release_id, "release_id")
    commit = _validate_git_commit(git_commit)
    integer(published_at, "published_at", minimum=1)
    validated_apps = _validate_host_apps(dict(host_apps))
    validated_services = _validate_release_services(dict(services))
    serialized_services: dict[str, dict[str, Any]] = {}
    for ref, item in sorted(validated_services.items()):
        svc_entry: dict[str, Any] = {
            "service_id": item.service_id,
            "domain": item.domain,
            "template_id": item.template_id,
            "image": item.image,
            "service_contract_sha256": item.service_contract_sha256,
            "protocol_versions": {
                "api": {"min": item.api_min, "max": item.api_max},
                "gateway_conduit": item.gateway_conduit_version,
            },
            "state_schema_version": item.state_schema_version,
            "compatible_from": item.compatible_from,
        }
        if item.readiness_probe is not None:
            svc_entry["readiness_probe"] = copy.deepcopy(item.readiness_probe)
        serialized_services[ref] = svc_entry
    document: dict[str, Any] = {
        "schema": SUITE_RELEASE_SCHEMA,
        "version": SUITE_RELEASE_VERSION,
        "release_id": release_id,
        "git_commit": commit,
        "published_at": published_at,
        "host_apps": validated_apps,
        "services": serialized_services,
    }
    canonical(document)
    return document


def sign_suite_release(
    document: Mapping[str, Any],
    *,
    key_id: str,
    private_key_bytes: bytes,
) -> dict[str, Any]:
    """Sign a canonical suite-release document with Ed25519 and embed its signature."""
    identifier(key_id, "key_id")
    if not isinstance(private_key_bytes, bytes) or len(private_key_bytes) != 32:
        raise PlanError("Ed25519 private key must be 32 raw bytes")
    unsigned = {k: v for k, v in document.items() if k != "signature"}
    # Re-validate unsigned body before signing
    record(
        unsigned,
        SUITE_RELEASE_SCHEMA,
        {"release_id", "git_commit", "published_at", "host_apps", "services"},
    )
    identifier(unsigned["release_id"], "release_id")
    _validate_git_commit(unsigned["git_commit"])
    integer(unsigned["published_at"], "published_at", minimum=1)
    _validate_host_apps(unsigned["host_apps"])
    _validate_release_services(unsigned["services"])

    unsigned_bytes = canonical(unsigned)
    payload_sha256 = hashlib.sha256(unsigned_bytes).hexdigest()
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError as exc:
        raise PlanError("Ed25519 signing requires the cryptography package") from exc
    sig_bytes = Ed25519PrivateKey.from_private_bytes(private_key_bytes).sign(
        SUITE_RELEASE_SIGNING_DOMAIN + unsigned_bytes
    )
    signed = copy.deepcopy(unsigned)
    signed["signature"] = {
        "algorithm": "ed25519",
        "key_id": key_id,
        "payload_sha256": payload_sha256,
        "value": base64.b64encode(sig_bytes).decode("ascii"),
    }
    canonical(signed)
    return signed


def _resolve_trusted_key(
    trusted_public_keys: Mapping[str, str | bytes],
    key_id: str,
) -> bytes:
    if key_id not in trusted_public_keys:
        raise PlanError("suite-release signer key_id is not trusted")
    raw = trusted_public_keys[key_id]
    if isinstance(raw, bytes):
        if len(raw) != 32:
            raise PlanError("trusted Ed25519 public key must be 32 bytes")
        return raw
    return _decode_b64_fixed(raw, 32, "Ed25519 public key")


def verify_suite_release(
    release: object,
    *,
    trusted_public_keys: Mapping[str, str | bytes],
    detached_signature: Mapping[str, object] | None = None,
) -> VerifiedSuiteRelease:
    """Fail-closed validation and Ed25519 signature verification of suite-release.json."""
    if not isinstance(trusted_public_keys, Mapping) or not trusted_public_keys:
        raise PlanError("trusted_public_keys must be a non-empty mapping")
    canonical(release)
    record(
        release,
        SUITE_RELEASE_SCHEMA,
        {"release_id", "git_commit", "published_at", "host_apps", "services"},
        {"signature"},
    )
    assert isinstance(release, dict)
    identifier(release["release_id"], "release_id")
    release_id = str(release["release_id"])
    git_commit = _validate_git_commit(release["git_commit"])
    integer(release["published_at"], "published_at", minimum=1)
    published_at = release["published_at"]
    assert isinstance(published_at, int) and not isinstance(published_at, bool)
    host_apps = _validate_host_apps(release["host_apps"])
    services = _validate_release_services(release["services"])

    sig_obj: object
    if detached_signature is not None:
        sig_obj = dict(detached_signature)
    elif "signature" in release:
        sig_obj = release["signature"]
    else:
        raise PlanError("suite-release is unsigned; Ed25519 signature is required")

    sig = fields(sig_obj, {"algorithm", "key_id", "payload_sha256", "value"})
    if sig["algorithm"] != "ed25519":
        raise PlanError("unsupported suite-release signature algorithm")
    key_id = reference(sig["key_id"], "signature.key_id")
    declared_payload_sha = _validate_sha256(sig["payload_sha256"], "signature.payload_sha256")
    sig_bytes = _decode_b64_fixed(sig["value"], 64, "Ed25519 signature")

    unsigned = {k: v for k, v in release.items() if k != "signature"}
    unsigned_bytes = canonical(unsigned)
    actual_payload_sha = hashlib.sha256(unsigned_bytes).hexdigest()
    if actual_payload_sha != declared_payload_sha:
        raise PlanError("suite-release payload_sha256 does not match signed body")

    public_key_bytes = _resolve_trusted_key(trusted_public_keys, key_id)
    try:
        from cryptography.exceptions import InvalidSignature, UnsupportedAlgorithm
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise PlanError("Ed25519 verification requires the cryptography package") from exc
    try:
        Ed25519PublicKey.from_public_bytes(public_key_bytes).verify(
            sig_bytes, SUITE_RELEASE_SIGNING_DOMAIN + unsigned_bytes
        )
    except InvalidSignature:
        raise PlanError("suite-release Ed25519 signature verification failed") from None
    except UnsupportedAlgorithm:
        raise PlanError("Ed25519 signature verification is unsupported") from None

    document_sha256 = hashlib.sha256(canonical(release)).hexdigest()
    return VerifiedSuiteRelease(
        release_id=release_id,
        git_commit=git_commit,
        published_at=published_at,
        payload_sha256=actual_payload_sha,
        document_sha256=document_sha256,
        signer_key_id=key_id,
        host_apps=host_apps,
        services=services,
        raw=copy.deepcopy(release),
    )


def build_suite_release_lock(verified: VerifiedSuiteRelease) -> dict[str, Any]:
    """Emit a canonical fleet-manager.suite-release-lock v1 pinning verified digests."""
    locked_services: dict[str, dict[str, Any]] = {}
    for ref, item in sorted(verified.services.items()):
        locked_services[ref] = {
            "service_id": item.service_id,
            "image": item.image,
            "image_digest": item.image_digest,
            "service_contract_sha256": item.service_contract_sha256,
            "state_schema_version": item.state_schema_version,
        }
    lock_doc: dict[str, Any] = {
        "schema": SUITE_RELEASE_LOCK_SCHEMA,
        "version": SUITE_RELEASE_LOCK_VERSION,
        "release_id": verified.release_id,
        "suite_release_sha256": verified.document_sha256,
        "payload_sha256": verified.payload_sha256,
        "services": locked_services,
    }
    canonical(lock_doc)
    return lock_doc


def resolve_locked_release(
    release: object,
    lock: object,
    *,
    trusted_public_keys: Mapping[str, str | bytes],
    expected_release_lock: str | None = None,
    detached_signature: Mapping[str, object] | None = None,
) -> VerifiedSuiteRelease:
    """Verify suite-release.json against trusted keys and enforce exact suite-release.lock.json pins."""
    verified = verify_suite_release(
        release,
        trusted_public_keys=trusted_public_keys,
        detached_signature=detached_signature,
    )
    canonical(lock)
    record(
        lock,
        SUITE_RELEASE_LOCK_SCHEMA,
        {"release_id", "suite_release_sha256", "payload_sha256", "services"},
    )
    assert isinstance(lock, dict)
    identifier(lock["release_id"], "lock.release_id")
    if lock["release_id"] != verified.release_id:
        raise PlanError("suite-release.lock release_id does not match verified release")
    if expected_release_lock is not None:
        pinned_sha = normalize_release_lock_digest(expected_release_lock)
        if pinned_sha != verified.document_sha256:
            raise PlanError(
                "Fleet.spec.releaseLock suite_release_sha256 pin does not match verified suite-release"
            )
    lock_doc_sha = _validate_sha256(lock["suite_release_sha256"], "lock.suite_release_sha256")
    if lock_doc_sha != verified.document_sha256:
        raise PlanError("suite-release.lock suite_release_sha256 mismatch")
    lock_payload_sha = _validate_sha256(lock["payload_sha256"], "lock.payload_sha256")
    if lock_payload_sha != verified.payload_sha256:
        raise PlanError("suite-release.lock payload_sha256 mismatch")

    raw_services = lock["services"]
    if not isinstance(raw_services, dict) or not raw_services or len(raw_services) > MAX_ITEMS:
        raise PlanError("suite-release.lock services must be a non-empty bounded mapping")
    if set(raw_services) != set(verified.services):
        raise PlanError("suite-release.lock service set does not match verified release")
    for ref, lock_entry in raw_services.items():
        entry = fields(
            lock_entry,
            {"service_id", "image", "image_digest", "service_contract_sha256", "state_schema_version"},
        )
        expected = verified.services[ref]
        if (
            entry["service_id"] != expected.service_id
            or entry["image"] != expected.image
            or entry["image_digest"] != expected.image_digest
            or entry["service_contract_sha256"] != expected.service_contract_sha256
            or entry["state_schema_version"] != expected.state_schema_version
        ):
            raise PlanError(f"suite-release.lock digest mismatch for {ref}")
    return verified


def load_trusted_public_keys(path: Path) -> dict[str, str]:
    """Load trusted Ed25519 public keys from a JSON keyset file."""
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise PlanError("trusted public key file could not be read") from exc
    parsed = decode(raw_bytes)
    if not isinstance(parsed, dict) or not parsed:
        raise PlanError("trusted public key document must be a non-empty JSON object")
    if "keys" in parsed and set(parsed) <= {"schema", "version", "keys"}:
        keys_obj = parsed["keys"]
        if not isinstance(keys_obj, dict) or not keys_obj:
            raise PlanError("trusted public keyset 'keys' must be a non-empty mapping")
        key_map = keys_obj
    elif set(parsed) == {"key_id", "public_key"}:
        key_map = {str(parsed["key_id"]): parsed["public_key"]}
    else:
        key_map = parsed
    result: dict[str, str] = {}
    for key_id, b64_key in key_map.items():
        valid_id = reference(key_id, "trusted key_id")
        _decode_b64_fixed(b64_key, 32, f"trusted public key {valid_id}")
        assert isinstance(b64_key, str)
        result[valid_id] = b64_key
    return result
