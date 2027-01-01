"""Serialized additive v4 Gateway policy updates preserving incumbent slots and callers."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import TYPE_CHECKING, Any

from .planning import PlanError, canonical, decode, identifier

if TYPE_CHECKING:
    from .gateway_bootstrap import GatewaySlotTemplate

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _thread_lock_for(path: Path) -> threading.Lock:
    key = os.path.abspath(path)
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[key] = lock
        return lock


@contextmanager
def _policy_update_lock(policy_path: Path) -> Iterator[None]:
    """Serialize read-modify-write policy updates across threads and processes."""
    lock_path = policy_path.with_name(f".{policy_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock_for(lock_path):
        stream = lock_path.open("a+b")
        try:
            if sys.platform == "win32":
                import msvcrt

                if lock_path.stat().st_size == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                while True:
                    try:
                        msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.01)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if sys.platform == "win32":
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
        finally:
            stream.close()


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
    Serialized across threads and processes via an advisory lock adjacent to
    ``policy_path``.
    """
    with _policy_update_lock(policy_path):
        return _add_slot_to_policy_locked(
            policy_path=policy_path,
            keys_dir=keys_dir,
            slot=slot,
            callers=callers,
            dry_run=dry_run,
            now_epoch=now_epoch,
        )


def _write_owner_private_file(path: Path, data: bytes) -> None:
    """Atomically write an owner-private file created directly with mode 0600."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(os, "chmod") and os.name != "nt":
        os.chmod(path.parent, 0o700)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(tmp, flags, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            raise
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise PlanError(f"failed to write file {path.name}") from None


def _add_slot_to_policy_locked(
    *,
    policy_path: Path,
    keys_dir: Path,
    slot: GatewaySlotTemplate,
    callers: Sequence[tuple[str, tuple[str, ...]]] = (),
    dry_run: bool = False,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    from .gateway_bootstrap import (
        _PREFIX_RE,
        METHODS,
        POLICY_SCHEMA,
        _generate_p256_principal_key,
    )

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
        if hasattr(os, "chmod") and os.name != "nt":
            os.chmod(keys_dir, 0o700)
        written_keys: list[Path] = []
        try:
            for principal, pem in key_pems.items():
                key_path = keys_dir / f"{principal}.pem"
                _write_owner_private_file(key_path, pem)
                written_keys.append(key_path)
            _write_owner_private_file(policy_path, policy_bytes)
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
