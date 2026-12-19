"""CLI registration and dispatch for ``komodo-reconcile`` and ``render-reconcile-timer``."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from .komodo_live_reconcile import (
    DEFAULT_ADMIN_PASSWORD_SECRET,
    DEFAULT_ADMIN_USERNAME_SECRET,
    DEFAULT_KOMODO_URL,
    DEFAULT_RELEASES_URL,
    ReconcileTimerSpec,
    parse_service_map,
    read_secret_file,
    reconcile_komodo_live,
    render_reconcile_timer_units,
    write_reconcile_timer_units,
)


def register_komodo_reconcile_cli(commands: Any) -> None:
    """Register ``komodo-reconcile`` and ``render-reconcile-timer`` subcommands."""
    komodo_rec = commands.add_parser(
        "komodo-reconcile",
        help="Poll signed suite-oci-* releases, verify Ed25519 + lock, and converge live Komodo Core deployments",
    )
    komodo_rec.add_argument("--pubkeys", type=Path, required=True)
    komodo_rec.add_argument("--state-file", type=Path, required=True)
    komodo_rec.add_argument("--history-file", type=Path)
    komodo_rec.add_argument("--releases-url", default=DEFAULT_RELEASES_URL)
    komodo_rec.add_argument("--tag-prefix", default="suite-oci-")
    komodo_rec.add_argument("--komodo-url", default=DEFAULT_KOMODO_URL)
    komodo_rec.add_argument("--admin-username-secret", default=DEFAULT_ADMIN_USERNAME_SECRET)
    komodo_rec.add_argument("--admin-password-secret", default=DEFAULT_ADMIN_PASSWORD_SECRET)
    komodo_rec.add_argument("--admin-username-file", type=Path)
    komodo_rec.add_argument("--admin-password-file", type=Path)
    komodo_rec.add_argument(
        "--service-map",
        action="append",
        help="Repeatable service_ref=deployment_name mapping (defaults to standard 4-service topology)",
    )
    komodo_rec.add_argument("--dry-run", action="store_true")
    timer_cmd = commands.add_parser(
        "render-reconcile-timer",
        help="Deterministically render rootless systemd fleet-reconcile.{service,timer} units",
    )
    timer_cmd.add_argument("--fleet-manager-bin", required=True)
    timer_cmd.add_argument("--pubkeys-path", required=True)
    timer_cmd.add_argument("--state-path", required=True)
    timer_cmd.add_argument("--history-path", required=True)
    timer_cmd.add_argument("--komodo-url", default=DEFAULT_KOMODO_URL)
    timer_cmd.add_argument("--releases-url", default=DEFAULT_RELEASES_URL)
    timer_cmd.add_argument("--tag-prefix", default="suite-oci-")
    timer_cmd.add_argument("--on-boot-sec", default="2m")
    timer_cmd.add_argument("--on-unit-active-sec", default="5m")
    timer_cmd.add_argument("--randomized-delay-sec", default="15s")
    timer_cmd.add_argument("--admin-username-secret", default=DEFAULT_ADMIN_USERNAME_SECRET)
    timer_cmd.add_argument("--admin-password-secret", default=DEFAULT_ADMIN_PASSWORD_SECRET)
    timer_cmd.add_argument("--service-map", action="append")
    timer_cmd.add_argument("--unit-name", default="fleet-reconcile")
    timer_cmd.add_argument("--output-dir", type=Path)


def run_komodo_reconcile_cli(args: argparse.Namespace) -> dict[str, Any]:
    """Execute ``komodo-reconcile`` or ``render-reconcile-timer`` from parsed CLI args."""
    if args.command == "komodo-reconcile":
        admin_user = (
            read_secret_file(args.admin_username_file, "admin_username")
            if args.admin_username_file is not None
            else None
        )
        admin_pass = (
            read_secret_file(args.admin_password_file, "admin_password")
            if args.admin_password_file is not None
            else None
        )
        return reconcile_komodo_live(
            pubkeys_path=args.pubkeys,
            state_path=args.state_file,
            history_path=args.history_file,
            releases_url=args.releases_url,
            tag_prefix=args.tag_prefix,
            komodo_url=args.komodo_url,
            service_map=parse_service_map(args.service_map),
            admin_username=admin_user,
            admin_password=admin_pass,
            admin_username_secret=args.admin_username_secret,
            admin_password_secret=args.admin_password_secret,
            dry_run=args.dry_run,
        )
    timer_spec = ReconcileTimerSpec(
        fleet_manager_bin=args.fleet_manager_bin,
        pubkeys_path=args.pubkeys_path,
        state_path=args.state_path,
        history_path=args.history_path,
        komodo_url=args.komodo_url,
        releases_url=args.releases_url,
        tag_prefix=args.tag_prefix,
        on_boot_sec=args.on_boot_sec,
        on_unit_active_sec=args.on_unit_active_sec,
        randomized_delay_sec=args.randomized_delay_sec,
        admin_username_secret=args.admin_username_secret,
        admin_password_secret=args.admin_password_secret,
        service_map=parse_service_map(args.service_map),
        unit_name=args.unit_name,
    )
    if args.output_dir is not None:
        return write_reconcile_timer_units(timer_spec, args.output_dir)
    return {
        "schema": "fleet-manager.reconcile-timer-units",
        "version": 1,
        "unit_name": timer_spec.unit_name,
        "units": render_reconcile_timer_units(timer_spec),
    }
