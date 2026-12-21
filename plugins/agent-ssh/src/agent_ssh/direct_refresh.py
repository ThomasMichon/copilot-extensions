"""Refresh direct client profiles from an explicitly selected provider registry."""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fragment_registry, ssh_profile

MODULE = "builtin:direct"


@dataclass(frozen=True)
class DirectRefresh:
    registry_path: Path
    registry: dict[str, Any]
    module: dict[str, Any]
    aliases: tuple[str, ...]
    rendered_bytes: int


def prepare(registry_path: Path, config_d: Path | None, ssh_config: Path | None) -> DirectRefresh:
    source = registry_path.expanduser().resolve(strict=True)
    include_dir = (config_d or fragment_registry.managed_config_dir()).expanduser().resolve()
    if source.is_relative_to(include_dir):
        raise ValueError("The direct registry must be outside the OpenSSH Include directory")
    registry = ssh_profile.load_regular_source(source)
    if (
        registry.get("transport") != "direct"
        or registry.get("topology", "per-machine") != "per-machine"
        or "gate" in registry
        or "proxy_command_binary" in registry
    ):
        raise ValueError("A recipe-less per-machine direct registry is required")
    module_path, _ = ssh_profile.resolve_module_arg(MODULE)
    module = ssh_profile.load_regular_source(module_path)
    if module.get("proxy_command"):
        raise ValueError("The built-in direct module must not define a proxy recipe")
    ssh_profile.validate_profile_inputs(registry, module, require_transport_match=True)
    for row in registry["machines"]:
        if row.get("via", "direct") != "direct" or {
            key.casefold() for key in row.get("options", {})
        }.intersection({"proxycommand", "proxyjump"}):
            raise ValueError("A direct registry must not specify a proxy route")
    aliases = ssh_profile.profile_aliases(registry)
    if not aliases:
        raise ValueError("An empty direct registry cannot refresh client profiles")

    ssh_profile.validate_refresh_root(
        ssh_config.expanduser() if ssh_config is not None else None,
        config_d.expanduser() if config_d is not None else None,
    )
    ssh_profile.validate_publication_predecessor(
        registry, module,
        target_frag=ssh_profile.inspect_dry_run_target_fragment(
            config_d.expanduser() if config_d is not None else None, "direct",
        ),
        registry_path=source, module_path=MODULE, refresh_existing=True,
    )
    rendered = ssh_profile.render_fragment(
        registry, module, registry_path=source, module_path=MODULE,
    )
    return DirectRefresh(source, registry, module, aliases, len(rendered.encode("utf-8")))


def publish(
    plan: DirectRefresh, *, config_d: Path | None, ssh_config: Path | None,
) -> Path:
    return ssh_profile.write_fragment(
        plan.registry,
        plan.module,
        config_d=config_d.expanduser() if config_d is not None else None,
        ssh_config=ssh_config.expanduser() if ssh_config is not None else None,
        registry_path=plan.registry_path,
        module_path=MODULE,
        refresh_existing=True,
    )


def run(args: argparse.Namespace) -> int:
    from agent_cli_core import DryRunPlan, Tier

    try:
        plan = prepare(args.direct_registry, args.config_d, args.ssh_config)
        if args.apply:
            fragment = publish(plan, config_d=args.config_d, ssh_config=args.ssh_config)
        else:
            fragment = None
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"[FAIL] cannot refresh direct client profiles: {exc}", file=sys.stderr)
        return 2
    if fragment is None:
        preview = DryRunPlan(
            action="agent-ssh refresh-mesh",
            tier=Tier.MUTATE,
            target=str(plan.registry_path),
            steps=({
                "step": "refresh-direct-profile",
                "aliases": list(plan.aliases),
                "config_d": str((args.config_d or fragment_registry.managed_config_dir()).expanduser()),
                "rendered_bytes": plan.rendered_bytes,
                "ssh_config": str(args.ssh_config.expanduser()) if args.ssh_config is not None else None,
            },),
        )
        print(json.dumps(preview.to_dict(), indent=2, sort_keys=True))
    elif args.json:
        print(json.dumps({
            "ok": True, "registry": str(plan.registry_path),
            "fragment": str(fragment), "aliases": list(plan.aliases),
        }, indent=2))
    else:
        print(f"[OK] converged {len(plan.aliases)} direct host block(s) in {fragment}")
    return 0
