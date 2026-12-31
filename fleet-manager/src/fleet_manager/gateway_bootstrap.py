"""Unified Fleet Gateway PKI, principal keys, listener, and policy v4 bootstrapper.

Generates a complete, self-consistent ``fleet-gateway`` deployment bundle in one
deterministic call:

- EC P-256 Fleet CA certificate and private key (``tls/gateway-ca.{pem,key}``)
- Server TLS certificate and private key (``tls/server-{cert,key}.pem``) with
  explicit SANs (``fleet-gateway``, ``localhost``, ``127.0.0.1``, plus extras)
- EC P-256 principal keypairs (``keys/<principal>.pem``, mode ``0600``) for all
  service slots and callers
- ``config/listener.json`` (``fleet-manager.gateway-service-listener`` v1)
- ``config/policy.json`` (``fleet-manager.gateway-service-policy`` v4,
  ``machine-key-v1`` profile)

Both ``listener.json`` and ``policy.json`` are validated against
:class:`fleet_manager.gateway_service_listener.Listener` and
:func:`fleet_manager.gateway_service_context.parse_context` before returning,
and no private key material is ever printed to stdout.
"""

from __future__ import annotations

import base64
import datetime
import ipaddress
import json
import os
import re
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .planning import PlanError, canonical, decode, identifier, integer

METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
POLICY_SCHEMA = "fleet-manager.gateway-service-policy"
MACHINE_PROFILE = "machine-key-v1"

GATEWAY_BOOTSTRAP_SCHEMA = "fleet-manager.gateway-bootstrap-summary"
GATEWAY_BOOTSTRAP_VERSION = 1
DEFAULT_GATEWAY_PORT = 8443
DEFAULT_GATEWAY_HOST = "0.0.0.0"
DEFAULT_GATEWAY_ORIGIN = "https://fleet-gateway:8443"
DEFAULT_CONTAINER_TLS_DIR = "/run/tls"
DEFAULT_CERT_DAYS = 365
DEFAULT_TRUST_DAYS = 365

_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")
_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*\Z")


@dataclass(frozen=True)
class GatewaySlotTemplate:
    """One disjoint service slot definition for unified Fleet Gateway bootstrap."""

    name: str
    role: str
    principal: str
    prefix: str
    methods: tuple[str, ...]
    capabilities: tuple[str, ...] = ("http",)


DEFAULT_DISJOINT_SLOTS: tuple[GatewaySlotTemplate, ...] = (
    GatewaySlotTemplate(
        name="vault",
        role="vault",
        principal="fleet-vault",
        prefix="/api/v1/vault",
        methods=("GET", "POST"),
        capabilities=("http",),
    ),
    GatewaySlotTemplate(
        name="dispatch",
        role="dispatch",
        principal="fleet-dispatch",
        prefix="/api/v1/dispatch",
        methods=("DELETE", "GET", "PATCH", "POST", "PUT"),
        capabilities=("http",),
    ),
    GatewaySlotTemplate(
        name="pull-requests",
        role="pull-requests",
        principal="fleet-pull-requests",
        prefix="/api/v1/pull-requests",
        methods=("DELETE", "GET", "PATCH", "POST", "PUT"),
        capabilities=("http",),
    ),
    GatewaySlotTemplate(
        name="chat",
        role="chat",
        principal="fleet-chat",
        prefix="/api/v1/chat",
        methods=("GET", "POST"),
        capabilities=("http", "response-stream"),
    ),
    GatewaySlotTemplate(
        name="index",
        role="index",
        principal="fleet-index",
        prefix="/api/v1/index",
        methods=("GET", "POST"),
        capabilities=("http",),
    ),
)

BRIDGE_SLOT_TEMPLATE = GatewaySlotTemplate(
    name="bridge",
    role="bridge",
    principal="fleet-bridge",
    prefix="/api/v1/bridge",
    methods=("DELETE", "GET", "PATCH", "POST", "PUT"),
    capabilities=("http", "websocket"),
)

DEFAULT_CALLERS: tuple[tuple[str, tuple[str, ...], tuple[str, ...]], ...] = (
    (
        "fleet-client",
        ("chat", "dispatch", "index", "pull-requests", "vault"),
        ("DELETE", "GET", "PATCH", "POST", "PUT"),
    ),
    (
        "fleet-pull-requests",
        ("vault",),
        ("GET", "POST"),
    ),
)


def _b64url_32(value: int) -> str:
    return base64.urlsafe_b64encode(value.to_bytes(32, "big")).rstrip(b"=").decode("ascii")


def _validate_dns_name(name: str) -> str:
    if not isinstance(name, str) or not 0 < len(name) <= 253:
        raise PlanError(f"invalid SAN DNS name: {name!r}")
    lowered = name.lower()
    if not all(_DNS_LABEL_RE.fullmatch(label) for label in lowered.split(".")):
        raise PlanError(f"invalid SAN DNS name: {name!r}")
    return lowered


def _validate_ip_address(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        raise PlanError(f"invalid SAN IP address: {value!r}") from None


def _validate_origin(origin: str, port: int) -> str:
    if not isinstance(origin, str) or not origin.startswith("https://") or len(origin) > 512:
        raise PlanError("gateway origin must be a canonical https:// origin")
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.path
        or parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise PlanError("gateway origin must be a canonical https:// origin without path")
    origin_port = parsed.port if parsed.port is not None else 443
    if origin_port != port:
        raise PlanError("gateway origin port must match listener port")
    return origin


def _write_private_file(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(data)
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise PlanError(f"failed to write file {path.name}") from None


def _generate_pki(
    *,
    fleet: str,
    gateway: str,
    origin_hostname: str,
    san_dns: Sequence[str],
    san_ips: Sequence[str],
    cert_days: int,
    now_utc: datetime.datetime,
) -> tuple[bytes, bytes, bytes, bytes]:
    """Generate EC P-256 Fleet CA and signed server TLS certificate."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    except ImportError as exc:
        raise PlanError("init-gateway requires the auth/service-gateway extra") from exc

    dns_set: list[str] = []
    ip_set: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    try:
        ip_set.append(_validate_ip_address(origin_hostname))
    except PlanError:
        dns_set.append(_validate_dns_name(origin_hostname))
    for item in ("fleet-gateway", "localhost", *san_dns):
        norm = _validate_dns_name(item)
        if norm not in dns_set:
            dns_set.append(norm)
    for item in ("127.0.0.1", *san_ips):
        parsed_ip = _validate_ip_address(item)
        if parsed_ip not in ip_set:
            ip_set.append(parsed_ip)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_subject = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, f"{fleet}-gateway-ca")]
    )
    not_before = now_utc - datetime.timedelta(minutes=5)
    not_after = now_utc + datetime.timedelta(days=cert_days)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_subject)
        .issuer_name(ca_subject)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    server_key = ec.generate_private_key(ec.SECP256R1())
    server_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, gateway)])
    san_entries: list[x509.GeneralName] = [
        *(x509.DNSName(name) for name in dns_set),
        *(x509.IPAddress(addr) for addr in ip_set),
    ]
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(server_subject)
        .issuer_name(ca_subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()),
            critical=False,
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=False,
                key_encipherment=True,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_key_pem = ca_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    ca_cert_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    server_key_pem = server_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    server_cert_pem = server_cert.public_bytes(serialization.Encoding.PEM)
    return ca_key_pem, ca_cert_pem, server_key_pem, server_cert_pem


def _generate_p256_principal_key(principal: str) -> tuple[bytes, dict[str, str], str]:
    """Generate one EC P-256 principal keypair and return (pem, public_jwk, thumbprint)."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from joserfc.jwk import ECKey
    except ImportError as exc:
        raise PlanError("init-gateway requires the auth/service-gateway extra") from exc

    private_key = ec.generate_private_key(ec.SECP256R1())
    pem_bytes = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    numbers = private_key.public_key().public_numbers()
    jwk: dict[str, str] = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url_32(numbers.x),
        "y": _b64url_32(numbers.y),
        "kid": f"{principal}-p256",
    }
    thumbprint = ECKey.import_key(private_key).thumbprint()
    return pem_bytes, jwk, thumbprint


def parse_extra_callers(
    entries: Sequence[str] | None,
    *,
    valid_slots: Sequence[str],
) -> list[tuple[str, tuple[str, ...], tuple[str, ...]]]:
    """Parse repeatable ``principal=slot1,slot2[:METHOD1,METHOD2]`` caller declarations."""
    if not entries:
        return []
    slot_set = set(valid_slots)
    parsed: list[tuple[str, tuple[str, ...], tuple[str, ...]]] = []
    for raw in entries:
        principal, sep, spec = raw.partition("=")
        if not sep:
            raise PlanError("caller entries must use principal=slot1,slot2[:METHOD1,METHOD2]")
        identifier(principal, "caller principal")
        slots_part, colon, methods_part = spec.partition(":")
        slots = tuple(sorted({s.strip() for s in slots_part.split(",") if s.strip()}))
        if not slots or not set(slots) <= slot_set:
            raise PlanError(f"caller {principal} references unknown or empty slots")
        if colon:
            methods = tuple(sorted({m.strip().upper() for m in methods_part.split(",") if m.strip()}))
        else:
            methods = ("DELETE", "GET", "PATCH", "POST", "PUT")
        if not methods or not set(methods) <= METHODS:
            raise PlanError(f"caller {principal} specifies invalid HTTP methods")
        parsed.append((principal, slots, methods))
    return parsed


def init_gateway_bundle(
    *,
    output_dir: Path,
    fleet: str,
    gateway: str,
    host: str | None = None,
    port: int = DEFAULT_GATEWAY_PORT,
    origin: str = DEFAULT_GATEWAY_ORIGIN,
    remote: bool = True,
    container_tls_dir: str = DEFAULT_CONTAINER_TLS_DIR,
    slots: Sequence[GatewaySlotTemplate] = DEFAULT_DISJOINT_SLOTS,
    callers: Sequence[tuple[str, tuple[str, ...], tuple[str, ...]]] = DEFAULT_CALLERS,
    san_dns: Sequence[str] = (),
    san_ips: Sequence[str] = (),
    cert_days: int = DEFAULT_CERT_DAYS,
    trust_days: int = DEFAULT_TRUST_DAYS,
    revision: int | None = None,
    force: bool = False,
    dry_run: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Generate and self-validate a complete unified Fleet Gateway bootstrap bundle."""
    try:
        from .gateway_service_context import parse_context
        from .gateway_service_listener import Listener
    except ImportError as exc:
        raise PlanError("init-gateway requires the auth/service-gateway extra") from exc

    identifier(fleet, "fleet")
    identifier(gateway, "gateway")
    effective_host = host if host is not None else (DEFAULT_GATEWAY_HOST if remote else "127.0.0.1")
    integer(port, "port", minimum=1, maximum=65535)
    integer(cert_days, "cert_days", minimum=1, maximum=3650)
    integer(trust_days, "trust_days", minimum=1, maximum=3650)
    checked_origin = _validate_origin(origin, port)
    parsed_origin = urlsplit(checked_origin)
    assert parsed_origin.hostname is not None

    if not slots:
        raise PlanError("at least one Gateway slot is required")
    for slot in slots:
        identifier(slot.name, "slot name")
        identifier(slot.role, "slot role")
        identifier(slot.principal, "slot principal")
        if not _PREFIX_RE.fullmatch(slot.prefix):
            raise PlanError(f"invalid slot prefix: {slot.prefix!r}")

    tls_dir = output_dir / "tls"
    config_dir = output_dir / "config"
    keys_dir = output_dir / "keys"
    state_dir = output_dir / "state"
    sentinel_files = (
        tls_dir / "gateway-ca.pem",
        tls_dir / "server-cert.pem",
        config_dir / "listener.json",
        config_dir / "policy.json",
    )
    existing_bundle = any(path.exists() for path in sentinel_files)
    if existing_bundle and not force:
        raise PlanError("gateway bundle already exists in output_dir (pass --force to overwrite)")

    existing_revision = 0
    existing_policy = config_dir / "policy.json"
    if existing_policy.is_file():
        try:
            prev_doc = decode(existing_policy.read_bytes())
            if isinstance(prev_doc, dict) and isinstance(prev_doc.get("manifest"), dict):
                prev_rev = prev_doc["manifest"].get("revision")
                if type(prev_rev) is int and prev_rev >= 1:
                    existing_revision = prev_rev
        except (OSError, PlanError):
            existing_revision = 0

    if revision is None:
        effective_revision = existing_revision + 1 if existing_revision >= 1 else 1
    else:
        integer(revision, "revision", minimum=1, maximum=2**53 - 1)
        if existing_revision >= 1 and revision <= existing_revision:
            raise PlanError(
                f"replacement policy revision ({revision}) must exceed existing "
                f"revision ({existing_revision})"
            )
        effective_revision = revision

    # Reject duplicate caller principals with conflicting method sets to prevent silent widening.
    caller_map: dict[str, tuple[set[str], tuple[str, ...]]] = {}
    for caller_principal, caller_slots, caller_methods in callers:
        identifier(caller_principal, "caller principal")
        norm_methods = tuple(sorted(caller_methods))
        if not norm_methods or not set(norm_methods) <= METHODS:
            raise PlanError(f"caller {caller_principal} specifies invalid HTTP methods")
        if caller_principal in caller_map:
            existing_slots, existing_methods = caller_map[caller_principal]
            if existing_methods != norm_methods:
                raise PlanError(
                    f"duplicate caller principal {caller_principal!r} with conflicting methods "
                    "would widen authorization"
                )
            existing_slots.update(caller_slots)
        else:
            caller_map[caller_principal] = (set(caller_slots), norm_methods)

    now_ts = int(time.time()) if now_epoch is None else int(now_epoch)
    now_utc = datetime.datetime.fromtimestamp(now_ts, tz=datetime.timezone.utc)  # noqa: UP017
    trust_valid_until = now_ts + trust_days * 86400

    ca_key_pem, ca_cert_pem, server_key_pem, server_cert_pem = _generate_pki(
        fleet=fleet,
        gateway=gateway,
        origin_hostname=parsed_origin.hostname,
        san_dns=san_dns,
        san_ips=san_ips,
        cert_days=cert_days,
        now_utc=now_utc,
    )

    principal_names: list[str] = []
    for slot in slots:
        if slot.principal not in principal_names:
            principal_names.append(slot.principal)
    for caller_principal in caller_map:
        if caller_principal not in principal_names:
            principal_names.append(caller_principal)
    principal_names.sort()

    key_pems: dict[str, bytes] = {}
    key_jwks: dict[str, dict[str, str]] = {}
    key_thumbprints: dict[str, str] = {}
    for principal in principal_names:
        pem, jwk, thumbprint = _generate_p256_principal_key(principal)
        key_pems[principal] = pem
        key_jwks[principal] = jwk
        key_thumbprints[principal] = thumbprint

    key_sources = [
        {
            "name": f"{principal}-key",
            "provider": "local-p256",
            "reference": f"keys/{principal}.pem",
        }
        for principal in principal_names
    ]
    bindings = [
        {
            "provider": "local-p256",
            "reference": f"keys/{principal}.pem",
            "jwk": key_jwks[principal],
        }
        for principal in principal_names
    ]
    manifest_slots = [
        {
            "name": slot.name,
            "role": slot.role,
            "principal": slot.principal,
            "key_source": f"{slot.principal}-key",
            "routes": [
                {
                    "prefix": slot.prefix,
                    "methods": sorted(slot.methods),
                    "capabilities": sorted(slot.capabilities),
                }
            ],
        }
        for slot in sorted(slots, key=lambda item: item.name)
    ]

    policy_callers = [
        {
            "principal": principal,
            "key_source": f"{principal}-key",
            "slots": sorted(c_slots),
            "methods": list(c_methods),
        }
        for principal, (c_slots, c_methods) in sorted(caller_map.items())
    ]

    enrollment_mappings: list[dict[str, Any]] = []
    for slot in sorted(slots, key=lambda item: item.name):
        enrollment_mappings.append(
            {
                "principal": slot.principal,
                "kind": "service",
                "resource": slot.name,
                "key_source": f"{slot.principal}-key",
                "expires_at": trust_valid_until,
            }
        )
    for principal, (c_slots, _) in sorted(caller_map.items()):
        for slot_name in sorted(c_slots):
            enrollment_mappings.append(
                {
                    "principal": principal,
                    "kind": "caller",
                    "resource": slot_name,
                    "key_source": f"{principal}-key",
                    "expires_at": trust_valid_until,
                }
            )

    policy_doc: dict[str, Any] = {
        "schema": POLICY_SCHEMA,
        "version": 4,
        "manifest": {
            "schema": "fleet-manager.gateway-manifest",
            "version": 1,
            "fleet": fleet,
            "gateway": gateway,
            "revision": effective_revision,
            "roles": sorted({slot.role for slot in slots}),
            "key_sources": key_sources,
            "slots": manifest_slots,
        },
        "identity": {
            "profile": MACHINE_PROFILE,
            "audience": checked_origin,
            "trust_valid_until": trust_valid_until,
        },
        "bindings": bindings,
        "callers": policy_callers,
        "enrollment": {
            "mappings": enrollment_mappings,
        },
    }

    policy_bytes = json.dumps(policy_doc, indent=2, sort_keys=True).encode("utf-8") + b"\n"
    context, _ = parse_context(canonical(policy_doc), lambda: now_ts)

    tls_prefix = container_tls_dir.rstrip("/")
    listener_doc: dict[str, Any] = {
        "schema": "fleet-manager.gateway-service-listener",
        "version": 1,
        "fleet": fleet,
        "gateway": gateway,
        "host": effective_host,
        "port": port,
        "origin": checked_origin,
        "certificate": f"{tls_prefix}/server-cert.pem",
        "key": f"{tls_prefix}/server-key.pem",
        "remote": bool(remote),
    }
    listener_bytes = json.dumps(listener_doc, indent=2, sort_keys=True).encode("utf-8") + b"\n"

    # Stage and fully validate the candidate bundle BEFORE touching any incumbent files!
    stage_parent = output_dir.parent if output_dir.parent.exists() else None
    with tempfile.TemporaryDirectory(prefix=".gw-stage-", dir=stage_parent) as stage_raw:
        stage_root = Path(stage_raw)
        stage_tls = stage_root / "tls"
        stage_cfg = stage_root / "config"
        _write_private_file(stage_tls / "server-key.pem", server_key_pem, mode=0o600)
        _write_private_file(stage_tls / "server-cert.pem", server_cert_pem, mode=0o644)
        _write_private_file(stage_cfg / "listener.json", listener_bytes, mode=0o600)
        loaded_listener = Listener.load(stage_cfg / "listener.json")
        staged_tls_listener = Listener(
            fleet=loaded_listener.fleet,
            gateway=loaded_listener.gateway,
            host=loaded_listener.host,
            port=loaded_listener.port,
            origin=loaded_listener.origin,
            certificate=str(stage_tls / "server-cert.pem"),
            key=str(stage_tls / "server-key.pem"),
            remote=loaded_listener.remote,
            external_origin=loaded_listener.external_origin,
        )
        try:
            staged_tls_listener.tls()
        except ValueError as exc:
            raise PlanError(f"gateway listener validation failed: {exc}") from None

    if not dry_run:
        for directory in (tls_dir, config_dir, keys_dir, state_dir):
            directory.mkdir(parents=True, exist_ok=True)
            if hasattr(os, "chmod") and os.name != "nt":
                os.chmod(directory, 0o700)

        planned_writes: list[tuple[Path, bytes, int]] = [
            (tls_dir / "gateway-ca.key", ca_key_pem, 0o600),
            (tls_dir / "gateway-ca.pem", ca_cert_pem, 0o644),
            (tls_dir / "server-key.pem", server_key_pem, 0o600),
            (tls_dir / "server-cert.pem", server_cert_pem, 0o644),
            *((keys_dir / f"{principal}.pem", pem, 0o600) for principal, pem in key_pems.items()),
            (config_dir / "listener.json", listener_bytes, 0o600),
            (config_dir / "policy.json", policy_bytes, 0o600),
        ]
        backups: dict[Path, tuple[bytes, int] | None] = {}
        for target, _, mode in planned_writes:
            if target.is_file():
                backups[target] = (target.read_bytes(), mode)
            else:
                backups[target] = None
        written_paths: list[Path] = []
        try:
            for target, payload, mode in planned_writes:
                _write_private_file(target, payload, mode=mode)
                written_paths.append(target)
        except BaseException:
            for target in reversed(written_paths):
                prev = backups.get(target)
                if prev is None:
                    target.unlink(missing_ok=True)
                else:
                    prev_bytes, prev_mode = prev
                    try:
                        _write_private_file(target, prev_bytes, mode=prev_mode)
                    except PlanError:
                        pass
            raise

    return {
        "schema": GATEWAY_BOOTSTRAP_SCHEMA,
        "version": GATEWAY_BOOTSTRAP_VERSION,
        "fleet": fleet,
        "gateway": gateway,
        "origin": checked_origin,
        "host": effective_host,
        "revision": effective_revision,
        "dry_run": dry_run,
        "output_dir": str(output_dir),
        "policy_digest": context.digest,
        "trust_valid_until": trust_valid_until,
        "files": {
            "ca_cert": str(tls_dir / "gateway-ca.pem"),
            "server_cert": str(tls_dir / "server-cert.pem"),
            "listener": str(config_dir / "listener.json"),
            "policy": str(config_dir / "policy.json"),
            "keys_dir": str(keys_dir),
            "state_dir": str(state_dir),
        },
        "slots": [
            {"name": s.name, "principal": s.principal, "prefix": s.prefix}
            for s in sorted(slots, key=lambda item: item.name)
        ],
        "principals": {
            principal: {
                "key_file": str(keys_dir / f"{principal}.pem"),
                "thumbprint": key_thumbprints[principal],
            }
            for principal in principal_names
        },
    }


def add_slot_to_policy(
    *,
    policy_path: Path,
    keys_dir: Path,
    slot: GatewaySlotTemplate,
    callers: Sequence[tuple[str, tuple[str, ...]]] = (),
    dry_run: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Additively publish one new slot and dedicated caller keys on an existing v4 policy.

    Preserves incumbent TLS material, trust lifetime, existing slots, and
    existing caller records verbatim so unrelated active grants keep their
    exact fingerprints across live reload. Never widens an existing caller.
    """
    try:
        from .gateway_service_context import parse_context
    except ImportError as exc:
        raise PlanError("add_slot_to_policy requires the auth/service-gateway extra") from exc

    identifier(slot.name, "slot name")
    identifier(slot.role, "slot role")
    identifier(slot.principal, "slot principal")
    if not _PREFIX_RE.fullmatch(slot.prefix):
        raise PlanError(f"invalid slot prefix: {slot.prefix!r}")
    if not slot.methods or not set(slot.methods) <= METHODS:
        raise PlanError("slot specifies invalid HTTP methods")

    if not policy_path.is_file():
        raise PlanError("existing policy.json is required for additive slot update")
    raw_policy = policy_path.read_bytes()
    doc = decode(raw_policy)
    if (
        not isinstance(doc, dict)
        or doc.get("schema") != POLICY_SCHEMA
        or doc.get("version") != 4
    ):
        raise PlanError("additive slot update requires an existing policy v4 document")

    manifest = doc.get("manifest")
    identity = doc.get("identity")
    bindings = doc.get("bindings")
    existing_callers = doc.get("callers")
    enrollment = doc.get("enrollment")
    if (
        not isinstance(manifest, dict)
        or not isinstance(identity, dict)
        or not isinstance(bindings, list)
        or not isinstance(existing_callers, list)
        or not isinstance(enrollment, dict)
        or not isinstance(enrollment.get("mappings"), list)
    ):
        raise PlanError("existing policy v4 document is malformed")

    trust_valid_until = identity.get("trust_valid_until")
    prev_revision = manifest.get("revision")
    if type(trust_valid_until) is not int or type(prev_revision) is not int or prev_revision < 1:
        raise PlanError("existing policy v4 revision or trust_valid_until is invalid")

    existing_slots = manifest.get("slots", [])
    existing_key_sources = manifest.get("key_sources", [])
    existing_roles = manifest.get("roles", [])
    if (
        not isinstance(existing_slots, list)
        or not isinstance(existing_key_sources, list)
        or not isinstance(existing_roles, list)
    ):
        raise PlanError("existing policy v4 manifest lists are malformed")

    existing_slot_names = {s["name"] for s in existing_slots if isinstance(s, dict) and "name" in s}
    if slot.name in existing_slot_names:
        raise PlanError(f"slot {slot.name!r} already exists in policy")

    existing_principals = {
        *(s["principal"] for s in existing_slots if isinstance(s, dict) and "principal" in s),
        *(c["principal"] for c in existing_callers if isinstance(c, dict) and "principal" in c),
    }
    existing_key_source_names = {
        ks["name"] for ks in existing_key_sources if isinstance(ks, dict) and "name" in ks
    }

    new_principals: list[str] = [slot.principal]
    validated_callers: list[tuple[str, tuple[str, ...]]] = []
    seen_new_callers: set[str] = set()
    for caller_principal, caller_methods in callers:
        identifier(caller_principal, "caller principal")
        norm_methods = tuple(sorted(set(caller_methods)))
        if not norm_methods or not set(norm_methods) <= METHODS:
            raise PlanError(f"caller {caller_principal} specifies invalid HTTP methods")
        if caller_principal in seen_new_callers or caller_principal == slot.principal:
            raise PlanError(f"duplicate new principal {caller_principal!r}")
        seen_new_callers.add(caller_principal)
        new_principals.append(caller_principal)
        validated_callers.append((caller_principal, norm_methods))

    for principal in new_principals:
        if principal in existing_principals:
            raise PlanError(
                f"principal {principal!r} already exists; refusing to overwrite or widen incumbent"
            )
        if f"{principal}-key" in existing_key_source_names:
            raise PlanError(f"key_source '{principal}-key' already exists")
        if not dry_run and (keys_dir / f"{principal}.pem").exists():
            raise PlanError(f"key file for {principal!r} already exists in keys_dir")

    key_pems: dict[str, bytes] = {}
    key_jwks: dict[str, dict[str, str]] = {}
    key_thumbprints: dict[str, str] = {}
    for principal in sorted(new_principals):
        pem, jwk, thumbprint = _generate_p256_principal_key(principal)
        key_pems[principal] = pem
        key_jwks[principal] = jwk
        key_thumbprints[principal] = thumbprint

    next_revision = prev_revision + 1
    new_key_sources = [
        *existing_key_sources,
        *(
            {
                "name": f"{principal}-key",
                "provider": "local-p256",
                "reference": f"keys/{principal}.pem",
            }
            for principal in sorted(new_principals)
        ),
    ]
    new_bindings = [
        *bindings,
        *(
            {
                "provider": "local-p256",
                "reference": f"keys/{principal}.pem",
                "jwk": key_jwks[principal],
            }
            for principal in sorted(new_principals)
        ),
    ]
    new_slots = [
        *existing_slots,
        {
            "name": slot.name,
            "role": slot.role,
            "principal": slot.principal,
            "key_source": f"{slot.principal}-key",
            "routes": [
                {
                    "prefix": slot.prefix,
                    "methods": sorted(slot.methods),
                    "capabilities": sorted(slot.capabilities),
                }
            ],
        },
    ]
    new_callers = [
        *existing_callers,
        *(
            {
                "principal": caller_principal,
                "key_source": f"{caller_principal}-key",
                "slots": [slot.name],
                "methods": list(norm_methods),
            }
            for caller_principal, norm_methods in sorted(validated_callers)
        ),
    ]
    new_mappings = [
        *enrollment["mappings"],
        {
            "principal": slot.principal,
            "kind": "service",
            "resource": slot.name,
            "key_source": f"{slot.principal}-key",
            "expires_at": trust_valid_until,
        },
        *(
            {
                "principal": caller_principal,
                "kind": "caller",
                "resource": slot.name,
                "key_source": f"{caller_principal}-key",
                "expires_at": trust_valid_until,
            }
            for caller_principal, _ in sorted(validated_callers)
        ),
    ]

    updated_doc: dict[str, Any] = {
        **doc,
        "manifest": {
            **manifest,
            "revision": next_revision,
            "roles": sorted({*existing_roles, slot.role}),
            "key_sources": sorted(new_key_sources, key=lambda item: item["name"]),
            "slots": sorted(new_slots, key=lambda item: item["name"]),
        },
        "bindings": new_bindings,
        "callers": sorted(new_callers, key=lambda item: item["principal"]),
        "enrollment": {
            **enrollment,
            "mappings": new_mappings,
        },
    }

    now_ts = int(time.time()) if now_epoch is None else int(now_epoch)
    context, _ = parse_context(canonical(updated_doc), lambda: now_ts)
    policy_bytes = json.dumps(updated_doc, indent=2, sort_keys=True).encode("utf-8") + b"\n"

    if not dry_run:
        keys_dir.mkdir(parents=True, exist_ok=True)
        written_keys: list[Path] = []
        try:
            for principal, pem in key_pems.items():
                key_path = keys_dir / f"{principal}.pem"
                _write_private_file(key_path, pem, mode=0o600)
                written_keys.append(key_path)
            _write_private_file(policy_path, policy_bytes, mode=0o600)
        except BaseException:
            for key_path in written_keys:
                key_path.unlink(missing_ok=True)
            raise

    return {
        "schema": "fleet-manager.gateway-policy-additive-update",
        "version": 1,
        "revision": next_revision,
        "previous_revision": prev_revision,
        "dry_run": dry_run,
        "policy_digest": context.digest,
        "added_slot": {"name": slot.name, "principal": slot.principal, "prefix": slot.prefix},
        "added_principals": {
            principal: {
                "key_file": str(keys_dir / f"{principal}.pem"),
                "thumbprint": key_thumbprints[principal],
            }
            for principal in sorted(new_principals)
        },
    }
