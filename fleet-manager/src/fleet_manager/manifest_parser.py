"""Multi-document YAML/JSON manifest parsing and primitive field validators."""

from __future__ import annotations

import copy
import importlib
import json
import re
from typing import Any

from .planning import (
    MAX_BYTES,
    MAX_ITEMS,
    PlanError,
    boolean,
    canonical,
    identifier,
    integer,
)
from .role_bindings import fields, reference

MANIFEST_API_VERSION = "fleet.copilot-extensions.dev/v1"
COMPILED_SCHEMA = "fleet-manager.compiled-manifest"
COMPILED_VERSION = 1

SUPPORTED_KINDS = frozenset({
    "Fleet", "Machine", "ServiceDeployment", "PersistentContainer", "HostFederation",
})
ALLOWED_CONTAINER_RUNTIMES = frozenset({
    "podman-rootless-systemd", "podman-wsl", "none",
})
ALLOWED_ROLE_CLASSES = frozenset({"user-interactive", "non-interactive"})
ALLOWED_RETENTION_POLICIES = frozenset({"preserve-on-delete", "delete-on-delete", "ephemeral"})
ALLOWED_FEDERATION_CLIENTS = frozenset({"pull-requests", "dispatch", "index", "chat"})
CAPACITY_DIMENSIONS = ("cpuMillis", "memoryMiB", "diskGiB")

_VAULT_URI = re.compile(r"^vault://[A-Za-z0-9][A-Za-z0-9._/-]{0,254}\Z")
_IMMUTABLE_IMAGE = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[A-Za-z0-9][A-Za-z0-9._/-]*(?::[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}\Z"
)
_CONTAINER_PATH = re.compile(r"^/[A-Za-z0-9._/@+-]{1,255}\Z")
_MOUNT_PATH = re.compile(r"^/[A-Za-z0-9._/@+-]{1,511}\Z")
_LABEL_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{0,127}\Z")
_SCOPE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:/-]{0,127}\Z")

_SECRET_KEY_SUBSTRINGS = (
    "password",
    "passwd",
    "secret",
    "token",
    "apikey",
    "privatekey",
    "credential",
    "bearer",
    "authorization",
)
_SECRET_KEY_EXACT = frozenset({"pat"})
_PLAINTEXT_SECRET_PREFIXES = (
    "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_",
    "glpat-", "sk-", "xoxb-", "xoxp-", "AKIA", "-----BEGIN ",
)


def _is_secret_key(key_name: str) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", key_name.lower())
    if normalized in _SECRET_KEY_EXACT:
        return True
    return any(part in normalized for part in _SECRET_KEY_SUBSTRINGS)


def _unique_json_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PlanError("manifest contains duplicate keys")
        result[key] = value
    return result


def _decode_raw(raw: str | bytes) -> str:
    if isinstance(raw, bytes):
        if len(raw) > MAX_BYTES:
            raise PlanError("manifest exceeds byte limit")
        try:
            return raw.decode("utf-8")
        except UnicodeError as exc:
            raise PlanError("manifest must be valid UTF-8") from exc
    if isinstance(raw, str):
        if len(raw.encode("utf-8")) > MAX_BYTES:
            raise PlanError("manifest exceeds byte limit")
        return raw
    raise PlanError("manifest input must be text or bytes")


def _try_parse_json_documents(text: str) -> list[dict[str, object]] | None:
    stripped = text.strip()
    if not stripped:
        raise PlanError("manifest is empty")
    if stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped, object_pairs_hook=_unique_json_pairs)
    except PlanError:
        raise
    except RecursionError as exc:
        raise PlanError("manifest exceeds nesting limit") from exc
    except ValueError:
        return None
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list):
        if not parsed or len(parsed) > MAX_ITEMS:
            raise PlanError("manifest document list must be non-empty and bounded")
        docs: list[dict[str, object]] = []
        for item in parsed:
            if not isinstance(item, dict):
                raise PlanError("each manifest document must be an object")
            docs.append(item)
        return docs
    raise PlanError("manifest JSON root must be an object or array of objects")


def _load_yaml_documents(text: str) -> list[dict[str, object]]:
    try:
        yaml_mod: Any = importlib.import_module("yaml")
    except ImportError as exc:
        raise PlanError(
            "PyYAML is required to parse YAML fleet manifests; supply JSON or install PyYAML"
        ) from exc

    class _UniqueKeySafeLoader(yaml_mod.SafeLoader):  # type: ignore[misc]
        def compose_node(self, parent: Any, index: Any) -> Any:
            if self.check_event(yaml_mod.AliasEvent):
                raise PlanError("YAML aliases are not allowed in fleet manifests")
            event = self.peek_event()
            if getattr(event, "anchor", None) is not None:
                raise PlanError("YAML anchors are not allowed in fleet manifests")
            return super().compose_node(parent, index)

        def construct_mapping(self, node: Any, deep: bool = False) -> dict[str, object]:
            if not isinstance(node, yaml_mod.MappingNode):
                raise PlanError("manifest mapping node is invalid")
            self.flatten_mapping(node)
            mapping: dict[str, object] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise PlanError("manifest mapping keys must be strings")
                if key in mapping:
                    raise PlanError("manifest contains duplicate YAML keys")
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping

    try:
        loaded = list(yaml_mod.load_all(text, Loader=_UniqueKeySafeLoader))
    except PlanError:
        raise
    except RecursionError as exc:
        raise PlanError("manifest exceeds nesting limit") from exc
    except Exception as exc:
        raise PlanError("invalid YAML manifest document") from exc

    docs: list[dict[str, object]] = []
    for item in loaded:
        if item is None:
            continue
        if not isinstance(item, dict):
            raise PlanError("each manifest document must be a mapping")
        docs.append(item)
    if not docs:
        raise PlanError("manifest contains no resource documents")
    if len(docs) > MAX_ITEMS:
        raise PlanError("manifest exceeds document count limit")
    return docs


def parse_manifest_documents(raw: str | bytes) -> list[dict[str, object]]:
    """Parse a multi-document YAML or JSON fleet manifest with duplicate-key rejection."""
    text = _decode_raw(raw)
    json_docs = _try_parse_json_documents(text)
    docs = json_docs if json_docs is not None else _load_yaml_documents(text)
    canonical(docs)
    return docs


def validate_vault_uri(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or not _VAULT_URI.fullmatch(value)
        or "//" in value[len("vault://"):]
        or ".." in value.split("/")
    ):
        raise PlanError(f"{label} must be a vault:// logical secret reference")
    return value


def validate_immutable_image(value: object, label: str) -> str:
    if not isinstance(value, str) or len(value) > 512 or not _IMMUTABLE_IMAGE.fullmatch(value):
        raise PlanError(f"{label} must be pinned by an immutable @sha256 digest")
    name_part = value.split("@", 1)[0]
    if "//" in name_part or ".." in name_part.split("/"):
        raise PlanError(f"{label} must be pinned by an immutable @sha256 digest")
    first_segment = name_part.split("/", 1)[0]
    if "/" in name_part and ":" in first_segment:
        port_text = first_segment.rsplit(":", 1)[1]
        if not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise PlanError(f"{label} registry port must be between 1 and 65535")
    return value


def check_no_plaintext_secrets(
    value: object,
    *,
    key_name: str | None = None,
    allow_vault_uri: bool = True,
) -> None:
    if key_name is not None and _is_secret_key(key_name):
        if not allow_vault_uri:
            raise PlanError("secret fields are prohibited in config; declare them under secrets or credentials")
        if isinstance(value, str):
            validate_vault_uri(value, "secret field")
        elif value is not None:
            raise PlanError("secret field must use a vault:// logical secret reference")
    if isinstance(value, str):
        if not allow_vault_uri and value.startswith("vault://"):
            raise PlanError(
                "vault:// secret references are prohibited in config; declare them under secrets or credentials"
            )
        if any(value.startswith(prefix) for prefix in _PLAINTEXT_SECRET_PREFIXES):
            raise PlanError("plaintext secret material is prohibited in manifests")
        return
    if isinstance(value, dict):
        for child_key, child_val in value.items():
            if not isinstance(child_key, str):
                raise PlanError("manifest object keys must be strings")
            check_no_plaintext_secrets(
                child_val, key_name=child_key, allow_vault_uri=allow_vault_uri
            )
        return
    if isinstance(value, list):
        for child in value:
            check_no_plaintext_secrets(child, allow_vault_uri=allow_vault_uri)


def _validate_string_map(value: object, label: str) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > MAX_ITEMS:
        raise PlanError(f"{label} must be a bounded string mapping")
    result: dict[str, str] = {}
    for key, item in sorted(value.items()):
        if not isinstance(key, str) or not _LABEL_KEY.fullmatch(key):
            raise PlanError(f"{label} key must be a bounded label identifier")
        if not isinstance(item, str) or len(item) > 512:
            raise PlanError(f"{label} values must be bounded strings")
        check_no_plaintext_secrets(item, key_name=key)
        result[key] = item
    return result


def validate_metadata(raw: object) -> dict[str, object]:
    meta = fields(raw, {"name"}, {"labels", "annotations"})
    result: dict[str, object] = {"name": reference(meta["name"], "metadata.name")}
    if "labels" in meta:
        result["labels"] = _validate_string_map(meta["labels"], "metadata.labels")
    if "annotations" in meta:
        result["annotations"] = _validate_string_map(meta["annotations"], "metadata.annotations")
    return result


def validate_capacity_block(raw: object, label: str) -> dict[str, int]:
    entry = fields(raw, set(CAPACITY_DIMENSIONS))
    result: dict[str, int] = {}
    for dim in CAPACITY_DIMENSIONS:
        integer(entry[dim], f"{label}.{dim}", minimum=0)
        val = entry[dim]
        assert isinstance(val, int) and not isinstance(val, bool)
        result[dim] = val
    return result


def validate_resources(raw: object, label: str) -> dict[str, dict[str, int]]:
    block = fields(raw, {"requests", "limits"})
    requests = validate_capacity_block(block["requests"], f"{label}.requests")
    limits = validate_capacity_block(block["limits"], f"{label}.limits")
    for dim in CAPACITY_DIMENSIONS:
        if limits[dim] < requests[dim]:
            raise PlanError(f"{label}.limits.{dim} cannot be below requests")
    return {"requests": requests, "limits": limits}


def validate_secrets(raw: object) -> dict[str, str]:
    if not isinstance(raw, dict) or len(raw) > MAX_ITEMS:
        raise PlanError("secrets must be a bounded mapping")
    return {
        reference(key, "secret name"): validate_vault_uri(val, "secret reference")
        for key, val in sorted(raw.items())
    }


def validate_credentials(raw: object, label: str) -> dict[str, object]:
    """Strictly validate non-secret credential bindings; reject arbitrary freeform payloads."""
    entry = fields(
        raw,
        set(),
        {"gatewayVaultBinding", "vaultRefs", "secretRef", "tokenRef", "scopes"},
    )
    result: dict[str, object] = {}
    if "gatewayVaultBinding" in entry:
        result["gatewayVaultBinding"] = reference(
            entry["gatewayVaultBinding"], f"{label}.gatewayVaultBinding"
        )
    if "secretRef" in entry:
        result["secretRef"] = validate_vault_uri(entry["secretRef"], f"{label}.secretRef")
    if "tokenRef" in entry:
        result["tokenRef"] = validate_vault_uri(entry["tokenRef"], f"{label}.tokenRef")
    if "vaultRefs" in entry:
        raw_refs = entry["vaultRefs"]
        if not isinstance(raw_refs, dict) or len(raw_refs) > MAX_ITEMS:
            raise PlanError(f"{label}.vaultRefs must be a bounded mapping")
        result["vaultRefs"] = {
            reference(k, f"{label}.vaultRefs key"): validate_vault_uri(v, f"{label}.vaultRefs")
            for k, v in sorted(raw_refs.items())
        }
    if "scopes" in entry:
        raw_scopes = entry["scopes"]
        if not isinstance(raw_scopes, list) or len(raw_scopes) > MAX_ITEMS:
            raise PlanError(f"{label}.scopes must be a bounded list")
        scopes: list[str] = []
        for scope in raw_scopes:
            if not isinstance(scope, str) or not _SCOPE_ID.fullmatch(scope):
                raise PlanError(f"{label}.scopes entries must be bounded scope identifiers")
            scopes.append(scope)
        if len(set(scopes)) != len(scopes):
            raise PlanError(f"{label}.scopes must not contain duplicates")
        result["scopes"] = sorted(scopes)
    return result


def validate_freeform_mapping(
    raw: object,
    label: str,
    *,
    allow_vault_uri: bool = False,
) -> dict[str, object]:
    if not isinstance(raw, dict) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label} must be a bounded mapping")
    canonical(raw)
    check_no_plaintext_secrets(raw, allow_vault_uri=allow_vault_uri)
    return copy.deepcopy(raw)


def validate_volumes(raw: object, *, default_retention: str, label: str) -> list[dict[str, object]]:
    if not isinstance(raw, list) or len(raw) > MAX_ITEMS:
        raise PlanError(f"{label} must be a bounded list")
    seen_names: set[str] = set()
    seen_paths: set[str] = set()
    result: list[dict[str, object]] = []
    for item in raw:
        entry = fields(
            item,
            {"name", "mountPath"},
            {"retentionPolicy", "sizeGiB", "readOnly", "deleteOnRemove"},
        )
        vol_name = reference(entry["name"], "volume name")
        if vol_name in seen_names:
            raise PlanError("duplicate volume name in workload")
        seen_names.add(vol_name)
        mount_path = entry["mountPath"]
        if (
            not isinstance(mount_path, str)
            or not _CONTAINER_PATH.fullmatch(mount_path)
            or ".." in mount_path.split("/")
        ):
            raise PlanError("volume mountPath must be a normalized absolute container path")
        if mount_path in seen_paths:
            raise PlanError("duplicate volume mountPath in workload")
        seen_paths.add(mount_path)
        retention = entry.get("retentionPolicy", default_retention)
        if not isinstance(retention, str) or retention not in ALLOWED_RETENTION_POLICIES:
            raise PlanError("unsupported volume retentionPolicy")
        read_only = entry.get("readOnly", False)
        boolean(read_only, "volume readOnly")
        delete_on_remove = entry.get("deleteOnRemove", False)
        boolean(delete_on_remove, "volume deleteOnRemove")
        normalized: dict[str, object] = {
            "name": vol_name,
            "mount_path": mount_path,
            "retention_policy": retention,
            "read_only": read_only,
            "delete_on_remove": delete_on_remove,
        }
        if "sizeGiB" in entry:
            integer(entry["sizeGiB"], "volume sizeGiB", minimum=1)
            normalized["size_gib"] = entry["sizeGiB"]
        result.append(normalized)
    result.sort(key=lambda item: str(item["name"]))
    return result


def validate_mount_path(value: object, label: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 512
        or not _MOUNT_PATH.fullmatch(value)
        or "//" in value
        or ".." in value.split("/")
    ):
        raise PlanError(f"{label} must be a normalized absolute path without traversal")
    return value


def validate_host_mounts(raw: object) -> list[dict[str, object]]:
    if not isinstance(raw, list) or len(raw) > MAX_ITEMS:
        raise PlanError("hostMounts must be a bounded list")
    result: list[dict[str, object]] = []
    for item in raw:
        if isinstance(item, str):
            parts = item.split(":")
            if len(parts) not in (2, 3):
                raise PlanError("hostMount string must be '<hostPath>:<mountPath>[:ro|rw]'")
            host_path = validate_mount_path(parts[0], "hostMount hostPath")
            mount_path = validate_mount_path(parts[1], "hostMount mountPath")
            mode = parts[2] if len(parts) == 3 else "rw"
            if mode not in ("ro", "rw"):
                raise PlanError("hostMount mode must be 'ro' or 'rw'")
            read_only = mode == "ro"
        else:
            entry = fields(item, {"hostPath", "mountPath"}, {"readOnly"})
            host_path = validate_mount_path(entry["hostPath"], "hostMount hostPath")
            mount_path = validate_mount_path(entry["mountPath"], "hostMount mountPath")
            raw_ro = entry.get("readOnly", False)
            boolean(raw_ro, "hostMount readOnly")
            assert isinstance(raw_ro, bool)
            read_only = raw_ro
        result.append({"host_path": host_path, "mount_path": mount_path, "read_only": read_only})
    result.sort(key=lambda item: (str(item["host_path"]), str(item["mount_path"])))
    return result


def validate_external_exposure(raw: object) -> dict[str, object]:
    if type(raw) is bool:
        return {"enabled": raw, "ports": [], "hostname": None}
    entry = fields(raw, {"enabled"}, {"ports", "hostname"})
    enabled = entry["enabled"]
    boolean(enabled, "externalExposure.enabled")
    ports: list[int] = []
    if "ports" in entry:
        raw_ports = entry["ports"]
        if not isinstance(raw_ports, list) or len(raw_ports) > 32:
            raise PlanError("externalExposure.ports must be a bounded list")
        for port in raw_ports:
            integer(port, "externalExposure port", minimum=1, maximum=65535)
            assert isinstance(port, int) and not isinstance(port, bool)
            ports.append(port)
        ports = sorted(set(ports))
    hostname: str | None = None
    if "hostname" in entry and entry["hostname"] is not None:
        raw_host = entry["hostname"]
        identifier(raw_host, "externalExposure.hostname")
        assert isinstance(raw_host, str)
        hostname = raw_host
    return {"enabled": enabled, "ports": ports, "hostname": hostname}
