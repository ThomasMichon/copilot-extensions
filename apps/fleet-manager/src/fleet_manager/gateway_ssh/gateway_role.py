"""Declarative Fleet Gateway role setup from ``machines.yaml`` declarations.

Configures a declared Linux host as a Fleet Gateway from declarative inputs
only (never an in-code machine table, never a source checkout on the Gateway,
and never Docker):

- Non-root restricted OpenSSH forwarding user drop-in (applied ONLY when an
  explicit ``approve_sshd_digest`` matches the planned drop-in digest).
- Published public Ed25519 host key (``host-keys.json``).
- Public membership directory (``directory.json``) derived dynamically from
  ``machines.yaml``.
- Optional rootless Podman Quadlet unit when containerized serving is declared
  (Docker declarations are explicitly refused).
- Provider-specific machine identity, tunnel, and session stay behind the
  injected :class:`GatewayProviderAdapter` seam.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .protocol import MAX_PEERS, Refused, encode, key_fingerprint, machine, public_key

ROLE_SCHEMA = "fleet-manager.gateway-ssh-role"
ROLE_VERSION = 1
_POSIX_USER = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,255}$")
_ALLOWED_RUNTIMES = frozenset({"native", "podman"})


class GatewayProviderAdapter(Protocol):
    """Observation must be read-only; ensure_session belongs to explicit apply."""

    def machine_identity(self) -> dict[str, Any]: ...

    def tunnel_status(self) -> dict[str, Any]: ...

    def ensure_session(self) -> dict[str, Any]: ...


@dataclass(frozen=True)
class DeclaredMember:
    name: str
    alias: str
    hostname: str
    environment: str
    user: str
    reverse_port: int | None = None
    inbound: bool = False
    outbound: bool = True
    public_key: str | None = None
    host_key: str | None = None
    via: str | None = None

    def to_directory_row(self) -> dict[str, Any]:
        return {
            "machine": self.name,
            "alias": self.alias,
            "hostname": self.hostname,
            "environment": self.environment,
            "user": self.user,
            "reverse_port": self.reverse_port,
            "inbound": self.inbound,
            "outbound": self.outbound,
            "public_key": self.public_key,
            "host_key": self.host_key,
            "via": self.via,
        }


@dataclass(frozen=True)
class GatewayRoleDeclaration:
    domain: str
    controller: str
    forwarding_user: str
    runtime: str
    release_ref: str
    members: tuple[DeclaredMember, ...]
    client_alive_interval: int = 30
    client_alive_count_max: int = 3
    force_command: str = "/usr/sbin/nologin"

    @property
    def declared_member_names(self) -> frozenset[str]:
        return frozenset(m.name for m in self.members)


def load_registry(path: Path) -> dict[str, Any]:
    """Load a ``machines.yaml`` (YAML or JSON) without introducing required deps."""
    raw = path.expanduser().read_text(encoding="utf-8")
    try:
        import yaml

        doc = yaml.safe_load(raw)
    except ImportError:
        try:
            doc = json.loads(raw)
        except ValueError as exc:
            raise Refused("pyyaml-required-for-yaml-registry") from exc
    except Exception as exc:
        raise Refused(f"invalid-machines-registry: {exc}") from exc
    if not isinstance(doc, dict):
        raise Refused("machines-registry-must-be-mapping")
    return doc


def _validate_posix_user(value: Any) -> str:
    if not isinstance(value, str) or not _POSIX_USER.fullmatch(value) or value == "root":
        raise Refused("invalid-non-root-forwarding-user")
    return value


def _validate_runtime(value: Any) -> str:
    if not isinstance(value, str):
        raise Refused("invalid-gateway-runtime")
    lowered = value.strip().casefold()
    if lowered == "docker":
        raise Refused("docker-runtime-not-supported; use podman or native")
    if lowered not in _ALLOWED_RUNTIMES:
        raise Refused(f"unsupported-gateway-runtime: {value}")
    return lowered


def _validate_release_ref(value: Any) -> str:
    if not isinstance(value, str) or not _SAFE_REF.fullmatch(value):
        raise Refused("invalid-released-artifact-ref")
    return value


def parse_gateway_declaration(
    doc: dict[str, Any],
    domain: str,
    *,
    controller_override: str | None = None,
) -> GatewayRoleDeclaration:
    """Derive Gateway role configuration and membership strictly from ``machines.yaml``."""
    machines_raw = doc.get("machines")
    domains_raw = doc.get("ssh_domains")
    if not isinstance(machines_raw, dict) or not machines_raw:
        raise Refused("machines-mapping-required")
    if not isinstance(domains_raw, dict) or domain not in domains_raw:
        raise Refused(f"ssh-domain-not-declared: {domain}")
    domain_spec = domains_raw[domain]
    if not isinstance(domain_spec, dict):
        raise Refused("invalid-ssh-domain-spec")

    controller = controller_override or domain_spec.get("controller")
    if not isinstance(controller, str) or controller not in machines_raw:
        raise Refused("gateway-controller-not-declared")
    machine(controller)

    gw_cfg = domain_spec.get("gateway") or {}
    if not isinstance(gw_cfg, dict):
        raise Refused("invalid-gateway-config")
    forwarding_user = _validate_posix_user(gw_cfg.get("forwarding_user", "fleet-gateway"))
    runtime = _validate_runtime(gw_cfg.get("runtime", "podman"))
    release_ref = _validate_release_ref(gw_cfg.get("release", "fleet-manager:released"))
    force_cmd = gw_cfg.get("force_command", "/usr/sbin/nologin")
    if not isinstance(force_cmd, str) or not force_cmd.startswith("/") or "\n" in force_cmd:
        raise Refused("invalid-force-command")

    raw_members = domain_spec.get("members")
    if not isinstance(raw_members, list) or not raw_members or len(raw_members) > MAX_PEERS:
        raise Refused("invalid-domain-members")

    members: list[DeclaredMember] = []
    seen_names: set[str] = set()
    seen_ports: set[int] = set()
    for raw_name in raw_members:
        if not isinstance(raw_name, str) or raw_name not in machines_raw:
            raise Refused(f"undeclared-domain-member: {raw_name}")
        machine(raw_name)
        if raw_name in seen_names:
            raise Refused(f"duplicate-domain-member: {raw_name}")
        seen_names.add(raw_name)
        entry = machines_raw[raw_name]
        if not isinstance(entry, dict):
            raise Refused(f"invalid-machine-entry: {raw_name}")
        raw_ssh = entry.get("ssh")
        ssh_cfg: dict[str, Any] = raw_ssh if isinstance(raw_ssh, dict) else {}
        raw_gw = ssh_cfg.get("gateway")
        gw_member: dict[str, Any] = raw_gw if isinstance(raw_gw, dict) else {}
        alias = str(gw_member.get("alias") or raw_name)
        machine(alias)
        hostname = str(entry.get("hostname") or raw_name)
        environment = str(entry.get("environment") or "linux")
        user = str(gw_member.get("user") or ssh_cfg.get("user") or forwarding_user)
        if not user or any(ord(c) < 32 or c.isspace() for c in user):
            raise Refused(f"invalid-member-user: {raw_name}")
        rev_port = gw_member.get("reverse_port")
        if rev_port is not None:
            if type(rev_port) is not int or not 1024 <= rev_port <= 65535:
                raise Refused(f"invalid-reverse-port: {raw_name}")
            if rev_port in seen_ports:
                raise Refused(f"duplicate-reverse-port: {rev_port}")
            seen_ports.add(rev_port)
        inbound = bool(gw_member.get("inbound", rev_port is not None))
        outbound = bool(gw_member.get("outbound", True))
        if inbound and rev_port is None and gw_member.get("via") is None:
            raise Refused(f"inbound-member-requires-reverse-port-or-via: {raw_name}")
        pub = gw_member.get("public_key")
        if pub is not None:
            pub = public_key(pub)
        hkey = gw_member.get("host_key")
        if hkey is not None:
            hkey = public_key(hkey)
        via = gw_member.get("via")
        if via is not None:
            if not isinstance(via, str) or via not in machines_raw or via == raw_name:
                raise Refused(f"invalid-via-target: {raw_name}")
            machine(via)
        members.append(
            DeclaredMember(
                name=raw_name,
                alias=alias,
                hostname=hostname,
                environment=environment,
                user=user,
                reverse_port=rev_port,
                inbound=inbound,
                outbound=outbound,
                public_key=pub,
                host_key=hkey,
                via=via,
            )
        )
    members.sort(key=lambda m: m.name)
    return GatewayRoleDeclaration(
        domain=domain,
        controller=controller,
        forwarding_user=forwarding_user,
        runtime=runtime,
        release_ref=release_ref,
        members=tuple(members),
        force_command=force_cmd,
    )


def render_sshd_dropin(decl: GatewayRoleDeclaration, *, state_dir: Path) -> str:
    """Render restricted OpenSSH forwarding-user configuration."""
    auth_keys = state_dir / "authorized_keys.forwarding"
    ports = sorted({m.reverse_port for m in decl.members if m.reverse_port is not None})
    permit_open = " ".join(f"127.0.0.1:{p}" for p in ports) if ports else "none"
    lines = [
        "# Managed by fleet-manager gateway-ssh-role; do not edit by hand.",
        f"# Domain: {decl.domain}  Controller: {decl.controller}",
        f"Match User {decl.forwarding_user}",
        "    AllowTcpForwarding yes",
        "    GatewayPorts no",
        "    AllowAgentForwarding no",
        "    X11Forwarding no",
        "    PermitTTY no",
        "    PermitUserRC no",
        f"    ClientAliveInterval {decl.client_alive_interval}",
        f"    ClientAliveCountMax {decl.client_alive_count_max}",
        f"    AuthorizedKeysFile {auth_keys}",
        f"    PermitOpen {permit_open}",
        f"    ForceCommand {decl.force_command}",
        "",
    ]
    return "\n".join(lines)


def render_podman_quadlet(decl: GatewayRoleDeclaration, *, state_dir: Path) -> str:
    """Render a rootless Podman systemd Quadlet unit using a released artifact ref."""
    if decl.runtime != "podman":
        raise Refused("quadlet-requires-podman-runtime")
    lines = [
        "[Unit]",
        f"Description=Fleet Gateway SSH service ({decl.domain})",
        "After=network-online.target",
        "",
        "[Container]",
        f"Image={decl.release_ref}",
        f"ContainerName=fleet-gateway-{decl.domain}",
        f"Volume={state_dir}:/var/lib/fleet-gateway:Z",
        "Network=host",
        "ReadOnly=true",
        "NoNewPrivileges=true",
        "",
        "[Service]",
        "Restart=always",
        "RestartSec=5",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def render_forwarding_authorized_keys(decl: GatewayRoleDeclaration) -> str:
    """Render restricted ``authorized_keys`` lines enforcing per-key forwarding scope."""
    ports = sorted({m.reverse_port for m in decl.members if m.reverse_port is not None})
    lines: list[str] = []
    for member in decl.members:
        if not member.public_key:
            continue
        opts = ["restrict"]
        if member.inbound and member.reverse_port is not None:
            opts.append(f'permitlisten="127.0.0.1:{member.reverse_port}"')
        if member.outbound and ports:
            opts.append("port-forwarding")
            for p in ports:
                opts.append(f'permitopen="127.0.0.1:{p}"')
        elif member.inbound and member.reverse_port is not None:
            opts.append("port-forwarding")
            opts.append('permitopen="none"')
        lines.append(f"{','.join(opts)} {member.public_key} {member.name}")
    return ("\n".join(lines) + "\n") if lines else ""


def _read_host_public_key(host_key_file: Path) -> tuple[str, str]:
    raw = host_key_file.expanduser().read_text(encoding="utf-8").strip()
    canonical_key = public_key(" ".join(raw.split()[:2]))
    return canonical_key, key_fingerprint(canonical_key)


def _sshd_plan_digest(sshd_dropin: Path, content: str) -> str:
    payload = encode({"path": str(sshd_dropin), "content": content})
    return hashlib.sha256(payload).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes, *, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        tmp.write_bytes(data)
        if os.name != "nt":
            os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _atomic_write_text(path: Path, text: str, *, mode: int) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def _default_sshd_validator(sshd_dropin: Path) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["sshd", "-t"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode == 0:
        return True, "sshd -t passed"
    return False, (proc.stderr or proc.stdout).strip() or f"sshd -t exited {proc.returncode}"


def plan_gateway_role(
    decl: GatewayRoleDeclaration,
    *,
    state_dir: Path,
    host_key_file: Path,
    sshd_dropin: Path | None = None,
    provider: GatewayProviderAdapter | None = None,
) -> dict[str, Any]:
    """Build a side-effect-free Gateway role plan from declarations and provider state."""
    resolved_state = state_dir.expanduser().resolve()
    host_key, host_fp = _read_host_public_key(host_key_file)
    dropin_path = (
        sshd_dropin.expanduser().resolve()
        if sshd_dropin is not None
        else Path("/etc/ssh/sshd_config.d/90-fleet-gateway-ssh.conf")
    )
    sshd_text = render_sshd_dropin(decl, state_dir=resolved_state)
    sshd_digest = _sshd_plan_digest(dropin_path, sshd_text)
    existing_sshd = ""
    if dropin_path.is_file():
        try:
            existing_sshd = dropin_path.read_text(encoding="utf-8")
        except OSError:
            existing_sshd = ""

    provider_info: dict[str, Any] = {}
    if provider is not None:
        try:
            provider_info = {
                "identity": provider.machine_identity(),
                "tunnel": provider.tunnel_status(),
            }
        except Exception:
            raise Refused("gateway-provider-observation-failed") from None

    directory_doc = {
        "schema": "fleet-manager.gateway-ssh-role-directory",
        "version": 1,
        "domain": decl.domain,
        "controller": decl.controller,
        "forwarding_user": decl.forwarding_user,
        "host_key": host_key,
        "host_key_fingerprint": host_fp,
        "members": [m.to_directory_row() for m in decl.members],
    }

    return {
        "schema": ROLE_SCHEMA,
        "version": ROLE_VERSION,
        "installation_mode": "released-artifact",
        "release_ref": decl.release_ref,
        "runtime": decl.runtime,
        "domain": decl.domain,
        "controller": decl.controller,
        "forwarding_user": decl.forwarding_user,
        "state_dir": str(resolved_state),
        "sshd_dropin_path": str(dropin_path),
        "sshd_change_needed": existing_sshd != sshd_text,
        "sshd_plan_digest": sshd_digest,
        "sshd_dropin_content": sshd_text,
        "podman_quadlet": (
            render_podman_quadlet(decl, state_dir=resolved_state)
            if decl.runtime == "podman"
            else None
        ),
        "directory": directory_doc,
        "provider": provider_info,
    }


def apply_gateway_role(
    decl: GatewayRoleDeclaration,
    *,
    state_dir: Path,
    host_key_file: Path,
    sshd_dropin: Path | None = None,
    quadlet_dir: Path | None = None,
    provider: GatewayProviderAdapter | None = None,
    approve_sshd_digest: str | None = None,
    sshd_validator: Callable[[Path], tuple[bool, str]] = _default_sshd_validator,
    sshd_reloader: Callable[[], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Materialize Gateway state, directory, host keys, optional Podman unit, and approved sshd."""
    plan = plan_gateway_role(
        decl,
        state_dir=state_dir,
        host_key_file=host_key_file,
        sshd_dropin=sshd_dropin,
        provider=provider,
    )
    if (
        plan["sshd_change_needed"] and approve_sshd_digest is not None
        and approve_sshd_digest != plan["sshd_plan_digest"]
    ):
        raise Refused("sshd-approval-digest-mismatch")
    if provider is not None:
        try:
            plan["provider"]["session"] = provider.ensure_session()
        except Exception:
            raise Refused("gateway-provider-session-failed") from None
    resolved_state = Path(plan["state_dir"])
    resolved_state.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(resolved_state, 0o700)

    host_keys_path = resolved_state / "host-keys.json"
    host_keys_doc = {
        "schema": "fleet-manager.gateway-host-keys",
        "version": 1,
        "controller": decl.controller,
        "host_key": plan["directory"]["host_key"],
        "fingerprint": plan["directory"]["host_key_fingerprint"],
    }
    _atomic_write_text(
        host_keys_path, json.dumps(host_keys_doc, indent=2, sort_keys=True) + "\n", mode=0o644,
    )

    directory_path = resolved_state / "directory.json"
    _atomic_write_text(
        directory_path, json.dumps(plan["directory"], indent=2, sort_keys=True) + "\n", mode=0o644,
    )

    auth_keys_path = resolved_state / "authorized_keys.forwarding"
    _atomic_write_text(auth_keys_path, render_forwarding_authorized_keys(decl), mode=0o600)

    quadlet_path: Path | None = None
    if plan["podman_quadlet"] is not None:
        target_qdir = (
            quadlet_dir.expanduser().resolve()
            if quadlet_dir is not None
            else resolved_state / "quadlet"
        )
        quadlet_path = target_qdir / f"fleet-gateway-{decl.domain}.container"
        _atomic_write_text(quadlet_path, plan["podman_quadlet"], mode=0o644)

    sshd_applied = False
    sshd_pending = False
    dropin_path = Path(plan["sshd_dropin_path"])
    if plan["sshd_change_needed"]:
        if approve_sshd_digest is None:
            sshd_pending = True
        else:
            prior_bytes: bytes | None = (
                dropin_path.read_bytes() if dropin_path.is_file() else None
            )
            _atomic_write_text(dropin_path, plan["sshd_dropin_content"], mode=0o644)
            valid, detail = sshd_validator(dropin_path)
            if not valid:
                if prior_bytes is None:
                    dropin_path.unlink(missing_ok=True)
                else:
                    _atomic_write_bytes(dropin_path, prior_bytes, mode=0o644)
                raise Refused(f"sshd-validation-failed: {detail}")
            if sshd_reloader is not None:
                reloaded, reload_detail = sshd_reloader()
                if not reloaded:
                    raise Refused(f"sshd-reload-failed: {reload_detail}")
            sshd_applied = True

    return {
        "schema": ROLE_SCHEMA,
        "version": ROLE_VERSION,
        "ok": True,
        "installation_mode": "released-artifact",
        "runtime": decl.runtime,
        "domain": decl.domain,
        "controller": decl.controller,
        "state_dir": str(resolved_state),
        "host_keys_path": str(host_keys_path),
        "directory_path": str(directory_path),
        "authorized_keys_path": str(auth_keys_path),
        "quadlet_path": str(quadlet_path) if quadlet_path is not None else None,
        "sshd_dropin_path": str(dropin_path),
        "sshd_applied": sshd_applied,
        "sshd_change_pending": sshd_pending,
        "sshd_plan_digest": plan["sshd_plan_digest"],
        "member_count": len(decl.members),
        **({"provider": plan["provider"]} if provider is not None else {}),
    }


__all__ = [
    "ROLE_SCHEMA",
    "ROLE_VERSION",
    "DeclaredMember",
    "GatewayProviderAdapter",
    "GatewayRoleDeclaration",
    "apply_gateway_role",
    "load_registry",
    "parse_gateway_declaration",
    "plan_gateway_role",
    "render_forwarding_authorized_keys",
    "render_podman_quadlet",
    "render_sshd_dropin",
]
