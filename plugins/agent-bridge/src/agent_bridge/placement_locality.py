"""Execution-space locality helpers for guarded placement admission."""

from __future__ import annotations

import socket
from collections.abc import Mapping
from typing import Any


def local_machine_key(
    resolver: Any = None, *, fallback_machine: str | None = None,
) -> str:
    """Selected logical execution-space key, with explicit legacy hostname fallback."""
    selected = getattr(getattr(resolver, "_local_machine", None), "key", None)
    if isinstance(selected, str) and selected.strip():
        return selected.strip().casefold()
    if isinstance(fallback_machine, str) and fallback_machine.strip():
        return fallback_machine.strip().casefold()
    return socket.gethostname().split(".", 1)[0].casefold()


def _local_machine_aliases(local_machine: str | None) -> frozenset[str]:
    """Accepted machine names for this execution space: logical key + legacy hostname."""
    keys: set[str] = set()
    if isinstance(local_machine, str) and local_machine.strip():
        clean = local_machine.strip().casefold()
        keys.add(clean)
        keys.add(clean.split(".", 1)[0])
    host = socket.gethostname().strip()
    if host:
        keys.add(host.casefold())
        keys.add(host.split(".", 1)[0].casefold())
    return frozenset(keys)


def _resolver_foreign_machines(
    resolver: Any, local_machine: str | None,
) -> frozenset[str]:
    """Return registered execution-space keys in ``resolver.machines`` other than ``local_machine``."""
    machines = getattr(resolver, "machines", None)
    if not isinstance(machines, Mapping):
        return frozenset()
    local_clean = (
        local_machine.strip().casefold()
        if isinstance(local_machine, str) and local_machine.strip()
        else None
    )
    return frozenset(
        k.strip().casefold()
        for k in machines
        if isinstance(k, str) and k.strip() and k.strip().casefold() != local_clean
    )


def sync_resolver_locality(db: Any, resolver: Any) -> str:
    """Propagate local and registered foreign execution-space keys onto ``db``."""
    local_key = getattr(getattr(resolver, "_local_machine", None), "key", None)
    if isinstance(local_key, str) and local_key.strip():
        db._local_machine = local_key.strip().casefold()
    local_host = local_machine_key(
        resolver, fallback_machine=getattr(db, "_local_machine", None),
    )
    foreign = _resolver_foreign_machines(resolver, local_host)
    if foreign or isinstance(getattr(resolver, "machines", None), Mapping):
        db._foreign_machine_keys = foreign
    return local_host


def _manager_local_machine(mgr: Any) -> str:
    resolver = getattr(mgr, "_resolver", None)
    db = getattr(mgr, "db", None) or getattr(mgr, "_db", None)
    db_machine = getattr(db, "_local_machine", None)
    return local_machine_key(resolver, fallback_machine=db_machine)


def _manager_foreign_machines(mgr: Any) -> frozenset[str]:
    resolver = getattr(mgr, "_resolver", None)
    db = getattr(mgr, "db", None) or getattr(mgr, "_db", None)
    local_host = _manager_local_machine(mgr)
    from_resolver = _resolver_foreign_machines(resolver, local_host)
    if from_resolver:
        return from_resolver
    raw: object = getattr(db, "_foreign_machine_keys", None)
    if isinstance(raw, (frozenset, set, list, tuple)):
        return frozenset(k for k in raw if isinstance(k, str))
    return frozenset()


def is_local_machine_name(
    machine: str | None,
    local_machine: str | None,
    *,
    foreign_machines: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True when ``machine`` matches this local execution space or legacy hostname.

    Registered execution-space keys resolve strictly before legacy hostname
    fallback so an explicitly foreign key (e.g. ``workstation`` when this bridge
    is ``workstation-wsl``) never becomes local merely because OS hostname matches.
    """
    if not isinstance(machine, str) or not machine.strip():
        return True
    cand = machine.strip().casefold()
    short = cand.split(".", 1)[0]
    local_clean = (
        local_machine.strip().casefold()
        if isinstance(local_machine, str) and local_machine.strip()
        else None
    )
    if local_clean and cand == local_clean:
        return True
    foreign = frozenset(
        k.strip().casefold()
        for k in (foreign_machines or ())
        if isinstance(k, str) and k.strip()
    )
    if cand in foreign or short in foreign:
        return False
    if local_clean and local_clean.endswith("-wsl") and cand == local_clean[:-4]:
        return False
    aliases = _local_machine_aliases(local_machine) - foreign
    return cand in aliases or short in aliases


def _is_local_live_row(
    row: Mapping[str, Any],
    local_machine: str | None,
    *,
    foreign_machines: frozenset[str] | set[str] | tuple[str, ...] | None = None,
) -> bool:
    """Return True only when a ``live_sessions`` row belongs to this local execution space."""
    if row.get("venue"):
        return False
    return is_local_machine_name(
        row.get("machine"), local_machine, foreign_machines=foreign_machines,
    )


def _is_local_agent_config(resolver: Any, cfg: Any) -> bool:
    """Return True iff ``cfg`` represents a local target (not command or remote SSH)."""
    explicit_type = getattr(cfg, "type", None)
    if explicit_type is not None and explicit_type != "local":
        return False
    if getattr(cfg, "spawn_command", None):
        return False
    host = getattr(cfg, "host", None)
    if host:
        is_loopback = getattr(resolver, "_is_local_loopback_agent", None)
        if callable(is_loopback):
            try:
                return bool(is_loopback(cfg))
            except Exception:
                return False
        return False
    return True
