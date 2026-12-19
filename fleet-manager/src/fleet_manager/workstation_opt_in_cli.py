"""CLI registration and dispatch for ``workstation-opt-in`` and ``gateway-tunnel-conduit``."""

from __future__ import annotations

import argparse
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .planning import PlanError
from .workstation_opt_in import (
    DEFAULT_CONDUIT_TTL_SECONDS,
    DEFAULT_GATEWAY_ORIGIN,
    DEFAULT_HEARTBEAT_INTERVAL_SECONDS,
    WorkstationOptInSpec,
    apply_workstation_opt_in,
    run_gateway_tunnel_conduit,
)


def register_workstation_opt_in_cli(commands: Any) -> None:
    """Register ``workstation-opt-in`` and ``gateway-tunnel-conduit`` subcommands."""
    opt_in = commands.add_parser(
        "workstation-opt-in",
        help="Project all 5 service-federation/v1 envelopes, optional Vault relay config, and Gateway conduit launchers",
    )
    opt_in.add_argument("--fleet", required=True)
    opt_in.add_argument("--gateway", required=True)
    opt_in.add_argument("--ssh-target", required=True)
    opt_in.add_argument(
        "--federation-dir",
        type=Path,
        default=Path.home() / ".copilot-extensions" / "federation",
    )
    opt_in.add_argument("--conduit-file", required=True)
    opt_in.add_argument("--ca-file", required=True)
    opt_in.add_argument("--client-proof-key-file", required=True)
    opt_in.add_argument("--client-principal", default="fleet-client")
    opt_in.add_argument("--gateway-origin", default=DEFAULT_GATEWAY_ORIGIN)
    opt_in.add_argument("--local-port", type=int, default=8443)
    opt_in.add_argument("--remote-port", type=int, default=8443)
    opt_in.add_argument("--vault-custodian", action="store_true")
    opt_in.add_argument("--vault-home-dir", type=Path)
    opt_in.add_argument("--vault-principal")
    opt_in.add_argument("--vault-slot", default="vault")
    opt_in.add_argument("--vault-installation")
    opt_in.add_argument("--vault-proof-key-file")
    opt_in.add_argument("--vault-account-policy-file")
    opt_in.add_argument("--vault-grants-file", type=Path)
    opt_in.add_argument("--slot-override", action="append", help="Repeatable domain=slot override")
    opt_in.add_argument("--fleet-manager-bin", default="fleet-manager")
    opt_in.add_argument("--windows-scheduled-task", action="store_true")
    opt_in.add_argument("--launcher-dir", type=Path)
    opt_in.add_argument("--dry-run", action="store_true")
    conduit_cmd = commands.add_parser(
        "gateway-tunnel-conduit",
        help="Run self-healing loopback SSH tunnel to Fleet Gateway and refresh gateway-conduit.json v2",
    )
    conduit_cmd.add_argument("--ssh-target", required=True)
    conduit_cmd.add_argument("--gateway-origin", default=DEFAULT_GATEWAY_ORIGIN)
    conduit_cmd.add_argument("--conduit-file", type=Path, required=True)
    conduit_cmd.add_argument("--local-port", type=int, default=8443)
    conduit_cmd.add_argument("--remote-port", type=int, default=8443)
    conduit_cmd.add_argument("--local-host", default="127.0.0.1")
    conduit_cmd.add_argument("--ssh-binary", default="ssh")
    conduit_cmd.add_argument("--ssh-identity-file")
    conduit_cmd.add_argument("--ca-file", type=Path)
    conduit_cmd.add_argument("--ttl-seconds", type=float, default=DEFAULT_CONDUIT_TTL_SECONDS)
    conduit_cmd.add_argument(
        "--interval-seconds", type=float, default=DEFAULT_HEARTBEAT_INTERVAL_SECONDS
    )
    conduit_cmd.add_argument("--max-iterations", type=int)


def run_workstation_opt_in_cli(
    args: argparse.Namespace,
    *,
    read_json: Callable[[Path, str], object],
) -> dict[str, Any]:
    """Execute ``workstation-opt-in`` or ``gateway-tunnel-conduit`` from parsed CLI args."""
    if args.command == "workstation-opt-in":
        overrides: dict[str, str] = {}
        for entry in args.slot_override or ():
            dom, sep, slot_val = entry.partition("=")
            if not sep or not dom or not slot_val:
                raise PlanError("--slot-override must use domain=slot")
            overrides[dom] = slot_val
        grants: tuple[dict[str, object], ...] = ()
        if args.vault_grants_file is not None:
            raw_grants = read_json(args.vault_grants_file, "vault grants")
            if not isinstance(raw_grants, list) or not all(
                isinstance(item, dict) for item in raw_grants
            ):
                raise PlanError("vault grants file must contain a JSON list of grant objects")
            grants = tuple(raw_grants)
        opt_spec = WorkstationOptInSpec(
            fleet=args.fleet,
            gateway=args.gateway,
            ssh_target=args.ssh_target,
            federation_dir=args.federation_dir,
            conduit_file=args.conduit_file,
            ca_file=args.ca_file,
            client_proof_key_file=args.client_proof_key_file,
            client_principal=args.client_principal,
            gateway_origin=args.gateway_origin,
            local_port=args.local_port,
            remote_port=args.remote_port,
            vault_custodian=args.vault_custodian,
            vault_home_dir=args.vault_home_dir,
            vault_principal=args.vault_principal,
            vault_slot=args.vault_slot,
            vault_installation=args.vault_installation,
            vault_proof_key_file=args.vault_proof_key_file,
            vault_account_policy_file=args.vault_account_policy_file,
            vault_grants=grants,
            slot_overrides=overrides or None,
            fleet_manager_bin=args.fleet_manager_bin,
            windows_scheduled_task=args.windows_scheduled_task,
        )
        return apply_workstation_opt_in(
            opt_spec, launcher_dir=args.launcher_dir, dry_run=args.dry_run
        )
    return run_gateway_tunnel_conduit(
        ssh_target=args.ssh_target,
        gateway_origin=args.gateway_origin,
        conduit_file=args.conduit_file,
        local_port=args.local_port,
        remote_port=args.remote_port,
        local_host=args.local_host,
        ssh_binary=args.ssh_binary,
        ssh_identity_file=args.ssh_identity_file,
        ca_file=args.ca_file,
        ttl_seconds=args.ttl_seconds,
        interval_seconds=args.interval_seconds,
        max_iterations=args.max_iterations,
    )
