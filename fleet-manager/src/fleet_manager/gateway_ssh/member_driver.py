"""Registry-derived Gateway SSH member profiles, ``via`` ProxyJump, and honest status.

Derives member enrollment checks, canonical SSH aliases, direct Gateway
reverse-port routes, and declared ``via`` host-mediated ``ProxyJump`` routes
directly from ``machines.yaml`` plus the Gateway's public directory.

Preserves accepted host keys, pinned entries, and unrelated SSH profiles in
``~/.ssh/config.d/`` across retries, and provides an honest ``status`` check
that never reports ``ready`` while any declared peer profile is missing,
stale, or unenrolled.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .protocol import MAX_PEERS, Refused, machine, public_key

MEMBER_SCHEMA = "fleet-manager.gateway-ssh-member"
MEMBER_VERSION = 1
_SAFE_USER = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_SAFE_HOST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,253}$")


@dataclass(frozen=True)
class PeerDeclaration:
    machine: str
    alias: str
    user: str | None
    inbound: bool
    outbound: bool
    reverse_port: int | None = None
    via: str | None = None
    via_machine: str | None = None
    target_host: str = "127.0.0.1"
    target_port: int = 22
    host_key: str | None = None


@dataclass(frozen=True)
class MemberTopology:
    domain: str
    controller: str
    local_machine: str
    local_outbound: bool
    peers: tuple[PeerDeclaration, ...]


@dataclass(frozen=True)
class MemberProfilePublication:
    fragment: Path
    fragment_text: str
    known_hosts: Path
    known_hosts_text: str


def _valid_user(value: Any, fallback: str) -> str:
    candidate = str(value or fallback)
    if not _SAFE_USER.fullmatch(candidate):
        raise Refused(f"invalid-peer-user: {candidate}")
    return candidate


def _valid_host(value: Any, fallback: str) -> str:
    candidate = str(value or fallback)
    if not _SAFE_HOST.fullmatch(candidate):
        raise Refused(f"invalid-peer-host: {candidate}")
    return candidate


def parse_member_topology(
    doc: dict[str, Any],
    domain: str,
    local_machine: str,
) -> MemberTopology:
    """Extract the local member's declared peers and ``via`` hops from ``machines.yaml``."""
    machines_raw = doc.get("machines")
    domains_raw = doc.get("ssh_domains")
    if not isinstance(machines_raw, dict) or local_machine not in machines_raw:
        raise Refused(f"local-machine-not-declared: {local_machine}")
    if not isinstance(domains_raw, dict) or domain not in domains_raw:
        raise Refused(f"ssh-domain-not-declared: {domain}")
    domain_spec = domains_raw[domain]
    if not isinstance(domain_spec, dict):
        raise Refused("invalid-ssh-domain-spec")

    controller = domain_spec.get("controller")
    if not isinstance(controller, str) or controller not in machines_raw:
        raise Refused("gateway-controller-not-declared")
    machine(controller)

    raw_members = domain_spec.get("members")
    if not isinstance(raw_members, list) or not raw_members or len(raw_members) > MAX_PEERS:
        raise Refused("invalid-domain-members")
    if local_machine not in raw_members:
        raise Refused(f"local-machine-not-in-domain: {local_machine}")

    local_entry = machines_raw[local_machine]
    local_ssh = local_entry.get("ssh") if isinstance(local_entry, dict) else {}
    local_gw = local_ssh.get("gateway") if isinstance(local_ssh, dict) else {}
    local_outbound = bool(local_gw.get("outbound", True)) if isinstance(local_gw, dict) else True

    alias_by_machine: dict[str, str] = {}
    via_graph: dict[str, str] = {}
    for name in raw_members:
        if not isinstance(name, str) or name not in machines_raw:
            raise Refused(f"undeclared-domain-member: {name}")
        machine(name)
        entry = machines_raw[name]
        raw_ssh_alias = entry.get("ssh") if isinstance(entry, dict) else None
        ssh_cfg: dict[str, Any] = raw_ssh_alias if isinstance(raw_ssh_alias, dict) else {}
        raw_gw_alias = ssh_cfg.get("gateway")
        gw_cfg: dict[str, Any] = raw_gw_alias if isinstance(raw_gw_alias, dict) else {}
        alias = str(gw_cfg.get("alias") or name)
        machine(alias)
        alias_by_machine[name] = alias
        via_entry = gw_cfg.get("via")
        if via_entry is not None:
            if not isinstance(via_entry, str) or via_entry not in machines_raw or via_entry == name:
                raise Refused(f"invalid-via-declaration: {name}")
            via_graph[name] = via_entry

    # Reject any cycle in the mediation graph (e.g. a -> b -> a).
    for start in via_graph:
        visited = {start}
        curr: str | None = via_graph.get(start)
        while curr is not None:
            if curr in visited:
                raise Refused(f"cyclic-via-declaration: {start}")
            visited.add(curr)
            curr = via_graph.get(curr)

    peers: list[PeerDeclaration] = []
    seen_aliases: set[str] = set()
    seen_ports: set[int] = set()
    for name in raw_members:
        if name == local_machine:
            continue
        entry = machines_raw[name]
        if not isinstance(entry, dict):
            raise Refused(f"invalid-machine-entry: {name}")
        raw_ssh = entry.get("ssh")
        ssh_cfg = raw_ssh if isinstance(raw_ssh, dict) else {}
        raw_gw = ssh_cfg.get("gateway")
        gw_cfg = raw_gw if isinstance(raw_gw, dict) else {}
        alias = alias_by_machine[name]
        folded = alias.casefold()
        if folded in seen_aliases:
            raise Refused(f"duplicate-peer-alias: {alias}")
        seen_aliases.add(folded)

        rev_port = gw_cfg.get("reverse_port")
        if rev_port is not None:
            if type(rev_port) is not int or not 1024 <= rev_port <= 65535:
                raise Refused(f"invalid-reverse-port: {name}")
            if rev_port in seen_ports:
                raise Refused(f"duplicate-reverse-port: {rev_port}")
            seen_ports.add(rev_port)

        via_raw = gw_cfg.get("via")
        via_alias: str | None = None
        via_machine: str | None = None
        if via_raw is not None:
            via_machine = str(via_raw)
            via_alias = alias_by_machine.get(via_machine, via_machine)
            machine(via_alias)

        inbound = bool(gw_cfg.get("inbound", rev_port is not None or via_alias is not None))
        outbound = bool(gw_cfg.get("outbound", True))
        declared_user = gw_cfg.get("user") or ssh_cfg.get("user")
        user = _valid_user(declared_user, "root") if declared_user else None
        target_host = _valid_host(
            gw_cfg.get("target_host") or (entry.get("hostname") if via_alias else None),
            "127.0.0.1",
        )
        tport = gw_cfg.get("target_port", 22)
        if type(tport) is not int or not 1 <= tport <= 65535:
            raise Refused(f"invalid-target-port: {name}")
        hkey = gw_cfg.get("host_key")
        if hkey is not None:
            hkey = public_key(hkey)

        peers.append(
            PeerDeclaration(
                machine=name,
                alias=alias,
                user=user,
                inbound=inbound,
                outbound=outbound,
                reverse_port=rev_port,
                via=via_alias,
                via_machine=via_machine,
                target_host=target_host,
                target_port=tport,
                host_key=hkey,
            )
        )
    peers.sort(key=lambda p: p.alias)
    return MemberTopology(
        domain=domain,
        controller=controller,
        local_machine=local_machine,
        local_outbound=local_outbound,
        peers=tuple(peers),
    )


def _index_directory(directory_doc: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(directory_doc, dict):
        return {}
    rows: Any = None
    for key in ("machines", "members", "peers"):
        candidate = directory_doc.get(key)
        if isinstance(candidate, list):
            rows = candidate
            break
    if not isinstance(rows, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("machine"), str):
            indexed[row["machine"]] = row
    return indexed


def _read_pinned_host_keys(known_hosts_path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    if not known_hosts_path.is_file():
        return pins
    for line in known_hosts_path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        parts = stripped.split()
        if len(parts) >= 3 and parts[1] == "ssh-ed25519":
            try:
                pins[parts[0]] = public_key(f"{parts[1]} {parts[2]}")
            except Refused:
                continue
    return pins


def reconcile_enrollment(
    topology: MemberTopology,
    directory_doc: dict[str, Any] | None,
    *,
    existing_pins: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compare declared inbound peers against the Gateway directory and accepted pins."""
    indexed = _index_directory(directory_doc)
    pins = dict(existing_pins or {})
    enrolled: list[dict[str, Any]] = []
    unenrolled: list[str] = []
    host_key_drift: list[dict[str, str]] = []

    for peer in topology.peers:
        if not peer.inbound:
            continue
        dir_row = indexed.get(peer.machine)
        # Host-mediated ``via`` targets may live strictly in machines.yaml or in the directory.
        if dir_row is None and peer.via is None:
            unenrolled.append(peer.machine)
            continue
        resolved_port = (
            dir_row.get("reverse_port")
            if isinstance(dir_row, dict) and dir_row.get("reverse_port") is not None
            else peer.reverse_port
        )
        resolved_hkey = (
            dir_row.get("host_key")
            if isinstance(dir_row, dict) and dir_row.get("host_key") is not None
            else peer.host_key
        )
        if resolved_hkey is not None:
            resolved_hkey = public_key(resolved_hkey)
        accepted = pins.get(peer.alias)
        if accepted is not None and resolved_hkey is not None and accepted != resolved_hkey:
            host_key_drift.append(
                {"alias": peer.alias, "pinned": accepted, "directory": resolved_hkey}
            )
            # Preserve accepted pin instead of silently overwriting it!
            resolved_hkey = accepted
        elif accepted is not None and resolved_hkey is None:
            resolved_hkey = accepted

        if peer.via is None and (type(resolved_port) is not int or resolved_hkey is None):
            unenrolled.append(peer.machine)
            continue

        enrolled.append(
            {
                "machine": peer.machine,
                "alias": peer.alias,
                "user": peer.user or _valid_user((dir_row or {}).get("user"), "root"),
                "reverse_port": resolved_port,
                "via": peer.via,
                "via_machine": peer.via_machine,
                "target_host": peer.target_host,
                "target_port": peer.target_port,
                "host_key": resolved_hkey,
            }
        )

    return {
        "enrolled": enrolled,
        "unenrolled": unenrolled,
        "host_key_drift": host_key_drift,
    }


def _quote(path: Path | str) -> str:
    value = str(path)
    if any(ord(c) < 32 or c in '"%' for c in value):
        raise Refused("unsafe-ssh-path")
    return f'"{value}"'


def render_member_ssh_fragment(
    topology: MemberTopology,
    enrolled: list[dict[str, Any]],
    *,
    gateway_alias: str,
    identity_file: Path,
    known_hosts_path: Path,
    existing_pins: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Render canonical managed OpenSSH fragment and preserved ``known_hosts`` content."""
    machine(gateway_alias)
    lines = [
        f"# Managed by fleet-manager gateway-ssh ({topology.domain}); do not edit by hand.",
        f"# Local member: {topology.local_machine}  Controller: {topology.controller}",
        "",
    ]
    pins: dict[str, str] = dict(existing_pins or {})

    if topology.local_outbound:
        for row in sorted(enrolled, key=lambda item: str(item["alias"])):
            alias = str(row["alias"])
            via = row.get("via")
            hkey = row.get("host_key")
            if isinstance(hkey, str) and alias not in pins:
                pins[alias] = hkey
            lines.append(f"Host {alias}")
            if via:
                lines.append(f"    HostName {row['target_host']}")
                lines.append(f"    Port {row['target_port']}")
                lines.append(f"    User {row['user']}")
                # When this machine IS the declared mediator, connect directly without self-jump.
                if row.get("via_machine") != topology.local_machine:
                    lines.append(f"    ProxyJump {via}")
            else:
                lines.append("    HostName 127.0.0.1")
                lines.append(f"    Port {row['reverse_port']}")
                lines.append(f"    User {row['user']}")
                lines.append(f"    ProxyJump {gateway_alias}")
            lines.append(f"    IdentityFile {_quote(identity_file)}")
            lines.append("    IdentitiesOnly yes")
            lines.append(f"    HostKeyAlias {alias}")
            if alias in pins:
                lines.append("    HostKeyAlgorithms ssh-ed25519")
                lines.append(f"    UserKnownHostsFile {_quote(known_hosts_path)}")
                lines.append("    GlobalKnownHostsFile none")
                lines.append("    StrictHostKeyChecking yes")
            lines.append("    CheckHostIP no")
            lines.append("    VerifyHostKeyDNS no")
            lines.append("    ServerAliveInterval 30")
            lines.append("    ServerAliveCountMax 3")
            lines.append("")

    kh_lines = [f"{alias} {pins[alias]}" for alias in sorted(pins)]
    kh_text = ("\n".join(kh_lines) + "\n") if kh_lines else ""
    return "\n".join(lines), kh_text


def fragment_filename(domain: str) -> str:
    machine(domain)
    return f"50-fleet-gateway-{domain}.conf"


def _atomic_write(path: Path, text: str, *, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(text.encode("utf-8"))
        if os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def default_known_hosts_path(config_d: Path, domain: str) -> Path:
    """Keep pin files OUTSIDE ``config.d/`` so ``Include config.d/*`` never parses them."""
    machine(domain)
    return config_d.expanduser().resolve().parent / f"known_hosts.fleet-gateway-{domain}"


def _ensure_root_ssh_include(config_d: Path, ssh_config: Path | None = None) -> None:
    """Ensure the root ``~/.ssh/config`` includes ``config.d/*`` on fresh hosts."""
    resolved_d = config_d.expanduser().resolve()
    root_cfg = (
        ssh_config.expanduser().resolve()
        if ssh_config is not None
        else resolved_d.parent / "config"
    )
    include_glob = f"{resolved_d.name}/*"
    include_line = f"Include {include_glob}"
    existing = root_cfg.read_text(encoding="utf-8") if root_cfg.is_file() else ""
    for line in existing.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("include ") and (
            include_glob in stripped or str(resolved_d) in stripped
        ):
            return
    updated = (
        f"{include_line}\n\n{existing}" if existing.strip() else f"{include_line}\n"
    )
    _atomic_write(root_cfg, updated, mode=0o600)


def converge_member_profiles(
    topology: MemberTopology,
    directory_doc: dict[str, Any] | None,
    *,
    config_d: Path,
    gateway_alias: str,
    identity_file: Path,
    known_hosts_path: Path | None = None,
    ssh_config: Path | None = None,
    profile_writer: Callable[[Path, str], None] | None = None,
    publish: Callable[[MemberProfilePublication], None] | None = None,
) -> dict[str, Any]:
    """Emit managed peer profiles while preserving accepted pins and unrelated files."""
    if publish is not None and profile_writer is not None:
        raise Refused("multiple-member-profile-writers")
    resolved_d = config_d.expanduser().resolve()
    kh_path = (
        known_hosts_path.expanduser().resolve()
        if known_hosts_path is not None
        else default_known_hosts_path(resolved_d, topology.domain)
    )
    existing_pins = _read_pinned_host_keys(kh_path)
    reconciled = reconcile_enrollment(topology, directory_doc, existing_pins=existing_pins)
    fragment_text, kh_text = render_member_ssh_fragment(
        topology,
        reconciled["enrolled"],
        gateway_alias=gateway_alias,
        identity_file=identity_file.expanduser().resolve(),
        known_hosts_path=kh_path,
        existing_pins=existing_pins,
    )
    frag_path = resolved_d / fragment_filename(topology.domain)
    if publish is not None:
        publish(MemberProfilePublication(frag_path, fragment_text, kh_path, kh_text))
    else:
        if kh_text:
            _atomic_write(kh_path, kh_text, mode=0o600)
        if profile_writer is not None:
            profile_writer(frag_path, fragment_text)
        else:
            _atomic_write(frag_path, fragment_text, mode=0o600)
            _ensure_root_ssh_include(resolved_d, ssh_config=ssh_config)

    return {
        "schema": MEMBER_SCHEMA,
        "version": MEMBER_VERSION,
        "domain": topology.domain,
        "local_machine": topology.local_machine,
        "fragment_path": str(frag_path),
        "known_hosts_path": str(kh_path),
        "emitted_aliases": [str(row["alias"]) for row in reconciled["enrolled"]],
        "unenrolled_peers": reconciled["unenrolled"],
        "host_key_drift": reconciled["host_key_drift"],
    }


def _declared_hosts_in_fragment(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    hosts: set[str] = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("host "):
            for token in stripped[5:].split():
                hosts.add(token)
    return hosts


def to_driver_result(member_status: dict[str, Any]) -> dict[str, Any]:
    """Project a rich member-status report onto the strict 5-key ``agent-ssh.driver-result`` v1."""
    return {
        "schema": "agent-ssh.driver-result",
        "version": 1,
        "state": str(member_status["state"]),
        "detail": str(member_status["detail"]),
        "auth_requests": list(member_status.get("auth_requests") or []),
    }


def check_member_status(
    topology: MemberTopology,
    directory_doc: dict[str, Any] | None,
    *,
    config_d: Path,
    gateway_alias: str,
    identity_file: Path,
    known_hosts_path: Path | None = None,
    supervisor_healthy: bool = False,
) -> dict[str, Any]:
    """Honest status check: never ``ready`` while any peer, pin, or supervisor is missing/stale."""
    resolved_d = config_d.expanduser().resolve()
    kh_path = (
        known_hosts_path.expanduser().resolve()
        if known_hosts_path is not None
        else default_known_hosts_path(resolved_d, topology.domain)
    )
    existing_pins = _read_pinned_host_keys(kh_path)
    reconciled = reconcile_enrollment(topology, directory_doc, existing_pins=existing_pins)
    expected_fragment, expected_kh = render_member_ssh_fragment(
        topology,
        reconciled["enrolled"],
        gateway_alias=gateway_alias,
        identity_file=identity_file.expanduser().resolve(),
        known_hosts_path=kh_path,
        existing_pins=existing_pins,
    )
    frag_path = resolved_d / fragment_filename(topology.domain)
    present_hosts = _declared_hosts_in_fragment(frag_path)
    expected_aliases = (
        [str(row["alias"]) for row in reconciled["enrolled"]] if topology.local_outbound else []
    )
    missing_aliases = [alias for alias in expected_aliases if alias not in present_hosts]
    current_text = frag_path.read_text(encoding="utf-8") if frag_path.is_file() else ""
    stale_profile = (not frag_path.is_file()) or (current_text != expected_fragment)
    current_kh = kh_path.read_text(encoding="utf-8") if kh_path.is_file() else ""
    missing_pins = bool(expected_kh) and (not kh_path.is_file() or current_kh != expected_kh)

    issues: list[str] = []
    if reconciled["unenrolled"]:
        issues.append("unenrolled peers: " + ", ".join(reconciled["unenrolled"]))
    if missing_aliases:
        issues.append("missing peer profiles: " + ", ".join(missing_aliases))
    elif stale_profile:
        issues.append("managed Gateway SSH profile fragment is stale or absent")
    if missing_pins:
        issues.append("host key pins missing or stale on disk")
    if reconciled["host_key_drift"]:
        drifted = [d["alias"] for d in reconciled["host_key_drift"]]
        issues.append("host key drift (kept accepted pin): " + ", ".join(drifted))
    if not supervisor_healthy:
        issues.append("member reverse-connector supervisor is not healthy")

    state = "ready" if not issues else "planned"
    detail = (
        f"all {len(expected_aliases)} declared peer profile(s) converged and supervisor healthy"
        if not issues
        else "; ".join(issues)
    )
    return {
        "schema": "fleet-manager.gateway-ssh-member-status",
        "version": 1,
        "state": state,
        "detail": detail,
        "auth_requests": [],
        "missing_aliases": missing_aliases,
        "unenrolled_peers": reconciled["unenrolled"],
        "stale_profile": stale_profile,
        "missing_pins": missing_pins,
        "supervisor_healthy": supervisor_healthy,
        "fragment_path": str(frag_path),
        "known_hosts_path": str(kh_path),
    }


__all__ = [
    "MEMBER_SCHEMA",
    "MEMBER_VERSION",
    "MemberTopology",
    "PeerDeclaration",
    "check_member_status",
    "converge_member_profiles",
    "default_known_hosts_path",
    "fragment_filename",
    "parse_member_topology",
    "reconcile_enrollment",
    "render_member_ssh_fragment",
    "to_driver_result",
]
