"""Refresh direct client profiles from an explicitly selected provider registry."""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fragment_registry, ssh_profile

MODULE = "builtin:direct"


@dataclass(frozen=True)
class DirectRefresh:
    selected_path: Path
    registry_path: Path
    registry_bytes: bytes
    registry: dict[str, Any]
    module_path: Path
    module_bytes: bytes
    module: dict[str, Any]
    aliases: tuple[str, ...]
    rendered_bytes: int


def _read_source(path: Path) -> bytes:
    def identity(info: os.stat_result) -> tuple[int, int, int, int]:
        if not stat.S_ISREG(info.st_mode) or ssh_profile._is_reparse(info):
            raise ValueError(f"SSH profile source must be a regular non-reparse file: {path}")
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    before = identity(path.lstat())
    if path.resolve(strict=True) != path:
        raise ValueError(f"SSH profile source is no longer canonical: {path}")
    flags = (
        os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    with os.fdopen(os.open(path, flags), "rb") as stream:
        if identity(os.fstat(stream.fileno())) != before:
            raise ValueError(f"SSH profile source changed while opening: {path}")
        data = stream.read()
        if identity(os.fstat(stream.fileno())) != before or identity(path.lstat()) != before:
            raise ValueError(f"SSH profile source changed while reading: {path}")
    return data


def prepare(registry_path: Path, config_d: Path | None, ssh_config: Path | None) -> DirectRefresh:
    selected = registry_path.expanduser().absolute()
    source = selected.parent.resolve(strict=True) / selected.name
    include_dir = (config_d or fragment_registry.managed_config_dir()).expanduser().resolve()
    if source.is_relative_to(include_dir):
        raise ValueError("The direct registry must be outside the OpenSSH Include directory")
    registry_bytes = _read_source(source)
    registry = fragment_registry._decode_mapping(registry_bytes.decode("utf-8-sig"), source)
    if (
        registry.get("transport") != "direct"
        or registry.get("topology", "per-machine") != "per-machine"
        or "gate" in registry
        or "proxy_command_binary" in registry
    ):
        raise ValueError("A recipe-less per-machine direct registry is required")
    module_path, _ = ssh_profile.resolve_module_arg(MODULE)
    module_bytes = _read_source(module_path)
    module = fragment_registry._decode_mapping(module_bytes.decode("utf-8-sig"), module_path)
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
    return DirectRefresh(
        selected, source, registry_bytes, registry, module_path, module_bytes,
        module, aliases, len(rendered.encode("utf-8")),
    )


def publish(
    plan: DirectRefresh, *, config_d: Path | None, ssh_config: Path | None,
) -> Path:
    def revalidate_sources() -> None:
        module_path, _ = ssh_profile.resolve_module_arg(MODULE)
        if (
            plan.selected_path.parent.resolve(strict=True) / plan.selected_path.name != plan.registry_path
            or _read_source(plan.registry_path) != plan.registry_bytes
            or module_path != plan.module_path
            or _read_source(module_path) != plan.module_bytes
        ):
            raise ValueError("Direct refresh source changed during preparation")

    return ssh_profile.write_fragment(
        plan.registry,
        plan.module,
        config_d=config_d.expanduser() if config_d is not None else None,
        ssh_config=ssh_config.expanduser() if ssh_config is not None else None,
        registry_path=plan.registry_path,
        module_path=MODULE,
        refresh_sources=revalidate_sources,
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
