"""Wave 4E CLI convergence for ``agent-ssh`` onto ``agent-cli-core``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat

AGENT_SSH_CONVERGENCE_GUID = "4a8b2e71-9c35-4f10-b6d4-1e7a9c2f5b80"

MIGRATION_MAP: dict[str, str] = {
    "check": "verify",
    "probe": "verify",
    "list-hosts": "mesh-status",
    "audit": "doctor",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("profile", "emit"): "emit-profile",
    ("profile", "doctor"): "doctor",
    ("mesh", "status"): "mesh-status",
    ("mesh", "refresh"): "refresh-mesh",
    ("host", "verify"): "verify",
    ("host", "explore"): "explore",
    ("host", "restore"): "restore-host",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "mesh-status --format jsonl",
    "doctor --format jsonl",
    "status --format json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "emit-profile <registry> --module <module.yaml> [--dry-run]",
    "refresh-mesh [--dry-run]",
    "restore-host --transport <t> --alias <a> [--dry-run]",
)

_CONVERGED_DRY_RUN_COMMANDS: frozenset[str] = frozenset(
    {"emit-profile", "refresh-mesh", "setup", "driver-dependencies", "copilot-config"}
)


def convergence_enabled() -> bool:
    """Return True unless ``agent-ssh`` subsystem or Wave 4E GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-ssh") or tripped(AGENT_SSH_CONVERGENCE_GUID))


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    while idx < len(tokens):
        if tokens[idx] == "--":
            return len(tokens)
        if tokens[idx].startswith("-"):
            idx += 1
            continue
        return idx
    return len(tokens)


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and noun-verb forms."""
    if argv is None:
        raw = list(sys.argv[1:])
        rewritten = _rewrite_tokens(raw)
        if rewritten != raw:
            sys.argv[1:] = rewritten
        return None
    return _rewrite_tokens(list(argv))


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if tokens == ["emit-profile", "--describe-contract"]:
        return tokens
    if not tokens or not convergence_enabled():
        return tokens
    idx = _find_verb_index(tokens)
    if idx >= len(tokens):
        return tokens
    first = tokens[idx]
    if (idx + 1) < len(tokens):
        mapped = _NOUN_VERB_MAP.get((first, tokens[idx + 1]))
        if mapped is not None:
            return [*tokens[:idx], mapped, *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(first)
    if canonical is None:
        return tokens
    from agent_cli_core import format_relearn_card

    card, _ = format_relearn_card(
        "agent-ssh",
        first,
        known_verbs=(
            "emit-profile",
            "verify",
            "explore",
            "mesh-status",
            "refresh-mesh",
            "doctor",
            "restore-host",
            "setup",
            "status",
        ),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def add_format_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="[DATA] output format: table, json, or jsonl (NDJSON)",
    )


def add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="[PROC] validate inputs and preview the mutation plan as JSON without host writes",
    )


def augment_ssh_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach Wave 4E ``--format`` and ``--dry-run`` flags to ``agent-ssh`` subparsers."""
    for data_verb in ("mesh-status", "doctor", "status", "explore"):
        p = sub.choices.get(data_verb)
        if p is not None:
            add_format_flag(p)
    for proc_verb in ("emit-profile", "refresh-mesh", "setup", "driver-dependencies"):
        p = sub.choices.get(proc_verb)
        if p is not None:
            add_dry_run_flag(p)
    cc = sub.choices.get("copilot-config")
    if cc is not None:
        for action in cc._actions:
            if isinstance(action, argparse._SubParsersAction):
                set_p = action.choices.get("set")
                if set_p is not None:
                    add_dry_run_flag(set_p)


def maybe_handle_dry_run(args: argparse.Namespace) -> int | None:
    """Enforce KillSwitch guards on ``--format`` and handle ``--dry-run`` plans."""
    if getattr(args, "out_format", None) is not None and not convergence_enabled():
        print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
        return 2
    if not bool(getattr(args, "dry_run", False)):
        return None
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _CONVERGED_DRY_RUN_COMMANDS:
        return None
    if cmd == "copilot-config" and getattr(args, "action", None) != "set":
        return None
    if bool(getattr(args, "apply", False)):
        print(
            f"[FAIL] agent-ssh {cmd}: --dry-run cannot be combined with --apply", file=sys.stderr
        )
        return 2
    if not convergence_enabled():
        print(
            f"[FAIL] agent-ssh {cmd}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        return 2

    from agent_cli_core import DryRunPlan, Tier

    if cmd == "emit-profile":
        from . import ssh_profile

        if bool(getattr(args, "print", False)):
            print(
                "[FAIL] agent-ssh emit-profile: --dry-run cannot be combined with --print",
                file=sys.stderr,
            )
            return 2
        if not ssh_profile.valid_write_mode(args):
            print(
                "[FAIL] targeted predecessor checks apply only to targeted writes",
                file=sys.stderr,
            )
            return 2
        try:
            cfg = ssh_profile.load_file(args.config)
            mod = ssh_profile.load_file(args.module)
        except (OSError, ValueError) as exc:
            print(f"[FAIL] invalid profile sources: {exc}", file=sys.stderr)
            return 2
        mod_name = mod.get("module")
        if not isinstance(mod_name, str) or not ssh_profile.is_valid_transport(mod_name):
            print("[FAIL] module.yaml has an invalid 'module' name", file=sys.stderr)
            return 2
        if cfg.get("transport") != mod_name:
            print("[FAIL] registry 'transport' must match module.yaml 'module'", file=sys.stderr)
            return 2
        try:
            rendered = ssh_profile.render_fragment(
                cfg,
                mod,
                registry_path=args.config.resolve(strict=True),
                module_path=args.module.resolve(strict=True),
            )
        except (OSError, KeyError, TypeError, ValueError) as exc:
            print(f"[FAIL] cannot render managed SSH fragment: {exc}", file=sys.stderr)
            return 2
        machines = cfg.get("machines", [])
        host_count = len(machines) if isinstance(machines, list) else 0
        step: dict[str, object] = {
            "step": "emit-ssh-profile",
            "transport": mod_name,
            "hosts": host_count,
            "rendered_bytes": len(rendered.encode("utf-8")),
            "target": getattr(args, "target", None),
            "config_d": str(args.config_d) if getattr(args, "config_d", None) else None,
        }
        plan = DryRunPlan(
            action="agent-ssh emit-profile",
            tier=Tier.MUTATE,
            target=str(args.config),
            steps=(step,),
        )
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0

    if cmd == "refresh-mesh":
        from . import mesh as mesh_mod

        src_path = args.path if args.path is not None else mesh_mod.find_machines_file()
        host_names: list[str] = []
        if src_path is not None:
            try:
                loaded = mesh_mod.load_mesh(
                    Path(src_path), strict=True, preferences=args.path is None
                )
                raw_machines = loaded.to_dict().get("machines", [])
                if isinstance(raw_machines, list):
                    host_names = [
                        str(m.get("name") or "")
                        for m in raw_machines
                        if isinstance(m, Mapping) and m.get("name")
                    ]
            except (OSError, UnicodeError, ValueError) as exc:
                print(f"[FAIL] cannot load mesh source: {exc}", file=sys.stderr)
                return 2
        plan = DryRunPlan(
            action="agent-ssh refresh-mesh",
            tier=Tier.MUTATE,
            target=str(src_path) if src_path is not None else "machines.yaml",
            steps=(
                {
                    "step": "refresh-ssh-mesh",
                    "machines": host_names,
                    "timeout": int(getattr(args, "timeout", 8)),
                },
            ),
        )
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0

    if cmd == "copilot-config":
        ws = str(getattr(args, "workspace", "") or "")
        if not ws.startswith("/"):
            print("[FAIL] --workspace must be an absolute POSIX path", file=sys.stderr)
            return 2
        plan = DryRunPlan(
            action="agent-ssh copilot-config set",
            tier=Tier.MUTATE,
            target=str(args.target),
            steps=({"step": "set-host-workspace", "target": str(args.target), "workspace": ws},),
        )
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0

    target_label = str(getattr(args, "machine", None) or "local")
    plan = DryRunPlan(
        action=f"agent-ssh {cmd}",
        tier=Tier.MUTATE,
        target=target_label,
        steps=({"step": f"ssh-{cmd}", "machine": target_label},),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def emit_formatted_payload(
    payload: Mapping[str, Any],
    *,
    raw_fmt: str,
    list_key: str | None = None,
    columns: Sequence[str] | None = None,
) -> int | None:
    """Emit structured ``[DATA]`` output in ``json``, ``jsonl``, or ``table`` format."""
    if not convergence_enabled():
        print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
        return 2
    if raw_fmt == "json":
        print(json.dumps(dict(payload), indent=2, sort_keys=True))
        return None
    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    rows: list[Mapping[str, object]]
    if list_key is not None and isinstance(payload.get(list_key), list):
        raw_list = payload[list_key]
        rows = [item for item in raw_list if isinstance(item, Mapping)]
    else:
        rows = [dict(payload)]
    emit_records(rows, fmt=fmt, columns=columns)
    return None
