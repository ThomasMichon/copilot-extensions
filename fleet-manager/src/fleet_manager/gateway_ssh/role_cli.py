"""CLI entrypoint for declarative Fleet Gateway role planning and setup."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .gateway_role import (
    apply_gateway_role,
    load_registry,
    parse_gateway_declaration,
    plan_gateway_role,
)
from .protocol import Refused


def register(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    role = subparsers.add_parser(
        "gateway-ssh-role",
        help="Plan or apply declarative Gateway SSH role setup (Podman/native, no Docker)",
    )
    verbs = role.add_subparsers(dest="gateway_role_verb", required=True)
    for verb in ("plan", "apply"):
        p = verbs.add_parser(verb, help=f"{verb.title()} declarative Gateway SSH role")
        p.add_argument("--machines", type=Path, required=True, help="Path to machines.yaml")
        p.add_argument("--domain", required=True, help="Declared ssh_domains.<name> entry")
        p.add_argument("--controller", help="Override declared controller machine name")
        p.add_argument("--state-dir", type=Path, required=True, help="Gateway local state directory")
        p.add_argument(
            "--host-key-file",
            type=Path,
            required=True,
            help="Path to the Gateway's public ssh-ed25519 host key file",
        )
        p.add_argument("--sshd-dropin", type=Path, help="Target sshd_config.d drop-in path")
        if verb == "apply":
            p.add_argument(
                "-n",
                "--dry-run",
                action="store_true",
                help="Preview planned Gateway role effects without writing files",
            )
            p.add_argument(
                "--quadlet-dir",
                type=Path,
                help="Directory to write rootless Podman Quadlet .container unit",
            )
            p.add_argument(
                "--approve-sshd-digest",
                help="Explicit SHA-256 digest from plan approving the sshd drop-in write",
            )
        p.add_argument("--json", action="store_true", help="Emit JSON output")


def run_cli(args: argparse.Namespace) -> int:
    try:
        doc = load_registry(args.machines)
        decl = parse_gateway_declaration(doc, args.domain, controller_override=args.controller)
        if args.gateway_role_verb == "plan" or getattr(args, "dry_run", False):
            result = plan_gateway_role(
                decl,
                state_dir=args.state_dir,
                host_key_file=args.host_key_file,
                sshd_dropin=args.sshd_dropin,
            )
            if getattr(args, "dry_run", False):
                result["dry_run"] = True
        else:
            result = apply_gateway_role(
                decl,
                state_dir=args.state_dir,
                host_key_file=args.host_key_file,
                sshd_dropin=args.sshd_dropin,
                quadlet_dir=getattr(args, "quadlet_dir", None),
                approve_sshd_digest=getattr(args, "approve_sshd_digest", None),
            )
    except (Refused, OSError, ValueError) as exc:
        print(f"fleet-manager gateway-ssh-role: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(
            f"gateway-ssh-role {args.gateway_role_verb}: domain={decl.domain} "
            f"controller={decl.controller} runtime={decl.runtime} members={len(decl.members)}"
        )
        if result.get("sshd_change_pending"):
            print(
                f"  sshd change pending explicit approval: "
                f"--approve-sshd-digest {result['sshd_plan_digest']}"
            )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet-manager")
    sub = parser.add_subparsers(dest="command", required=True)
    register(sub)
    args = parser.parse_args(list(argv) if argv is not None else None)
    return run_cli(args)
