"""Wave 4E CLI convergence for ``agent-machines`` onto ``agent-cli-core``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat

AGENT_MACHINES_CONVERGENCE_GUID = "5d9e3c14-7a28-4b61-9f03-2c8e6a4d1b95"

MIGRATION_MAP: dict[str, str] = {
    "list-packages": "discover",
    "check": "validate",
    "converge": "restore",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("package", "discover"): "discover",
    ("package", "validate"): "validate",
    ("package", "doctor"): "doctor",
    ("package", "plan"): "plan",
    ("machine", "restore"): "restore",
    ("machine", "plan"): "plan",
    ("machine", "doctor"): "doctor",
    ("machine", "discover"): "discover",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "discover --format jsonl",
    "plan --format jsonl",
    "doctor --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "restore [--repo <repo>] [--dry-run] [--apply]",
    "migrate --repo <repo> [--dry-run] [--apply]",
    "installation-repair [--required] [--dry-run] [--apply]",
)


def convergence_enabled() -> bool:
    """Return True unless ``agent-machines`` subsystem or Wave 4E GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-machines") or tripped(AGENT_MACHINES_CONVERGENCE_GUID))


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
        "agent-machines",
        first,
        known_verbs=("discover", "doctor", "plan", "validate", "restore", "migrate"),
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


def add_explicit_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--dry-run",
        dest="explicit_dry_run",
        action="store_true",
        default=False,
        help="[PROC] explicitly run non-mutating preview (mutually exclusive with --apply)",
    )


def augment_machines_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach Wave 4E ``--format`` and ``--dry-run`` flags and formatted output wrappers."""
    for data_verb in ("discover", "doctor", "plan", "validate", "restore", "migrate"):
        p = sub.choices.get(data_verb)
        if p is not None:
            add_format_flag(p)
            orig_fn = p.get_default("func")
            if callable(orig_fn):
                p.set_defaults(func=_wrap_formatted_handler(data_verb, orig_fn))
    for proc_verb in ("restore", "migrate", "installation-repair"):
        p = sub.choices.get(proc_verb)
        if p is not None:
            add_explicit_dry_run_flag(p)


def _wrap_formatted_handler(
    verb: str, orig_fn: Callable[[argparse.Namespace], int]
) -> Callable[[argparse.Namespace], int]:
    import contextlib
    import io

    def _wrapped(args: argparse.Namespace) -> int:
        raw_fmt = getattr(args, "out_format", None)
        explicit_dry = bool(getattr(args, "explicit_dry_run", False))
        if raw_fmt is None and not (
            explicit_dry and verb in ("restore", "migrate") and getattr(args, "json", False)
        ):
            return int(orig_fn(args))
        eff_fmt = str(raw_fmt or "json")
        orig_json = bool(getattr(args, "json", False))
        args.json = True
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = int(orig_fn(args))
        except Exception:
            if eff_fmt != "json":
                args.json = orig_json
            raise
        raw_text = buf.getvalue().strip()
        if not raw_text:
            return rc
        try:
            parsed = json.loads(raw_text)
        except ValueError:
            sys.stdout.write(buf.getvalue())
            return rc
        dry_action = (
            f"agent-machines {verb}"
            if (verb in ("restore", "migrate") and not getattr(args, "apply", False))
            else None
        )
        dry_target = str(getattr(args, "repo", None) or getattr(args, "machine", None) or "local")
        if verb == "plan" and isinstance(parsed, Mapping) and eff_fmt != "json":
            emit_machines_formatted(
                build_plan_step_rows(parsed),
                raw_fmt=eff_fmt,
                columns=("kind", "id", "disposition", "machine", "scope"),
            )
            return rc
        if verb in ("discover", "doctor") and isinstance(parsed, Mapping):
            cols = (
                ("repo", "enabled", "path")
                if verb == "discover"
                else ("repo", "status", "ok", "path")
            )
            emit_machines_formatted(parsed, raw_fmt=eff_fmt, list_key="repos", columns=cols)
            return rc
        if verb == "validate" and isinstance(parsed, list):
            rows = [item for item in parsed if isinstance(item, Mapping)]
            emit_machines_formatted(rows, raw_fmt=eff_fmt, columns=("level", "code", "message"))
            return rc
        if isinstance(parsed, Mapping):
            emit_machines_formatted(
                parsed,
                raw_fmt=eff_fmt,
                list_key="resources" if verb == "restore" and eff_fmt != "json" else None,
                columns=(
                    ("type", "id", "action", "status", "changed", "detail")
                    if verb == "restore"
                    else None
                ),
                dry_run_action=dry_action,
                dry_run_target=dry_target,
            )
            return rc
        sys.stdout.write(buf.getvalue())
        return rc

    return _wrapped


def validate_dry_run_and_format_guards(args: argparse.Namespace) -> int | None:
    """Enforce mutual exclusion with ``--apply`` and KillSwitch guards."""
    explicit_dry = bool(getattr(args, "explicit_dry_run", False))
    raw_fmt = getattr(args, "out_format", None)
    if explicit_dry and bool(getattr(args, "apply", False)):
        print(
            f"agent-machines {getattr(args, 'command', '')}: "
            "--dry-run cannot be combined with --apply",
            file=sys.stderr,
        )
        return 2
    if explicit_dry and not convergence_enabled():
        print(
            f"agent-machines {getattr(args, 'command', '')}: "
            "--dry-run is disabled by killswitch; refusing execution",
            file=sys.stderr,
        )
        return 2
    if raw_fmt is not None and not convergence_enabled():
        print("agent-machines: --format is disabled by killswitch", file=sys.stderr)
        return 2
    if cmd_needs_dry_run_plan_only(args):
        from agent_cli_core import DryRunPlan, Tier

        cmd = str(getattr(args, "command", "") or "")
        target = str(
            getattr(args, "project_root", None) or getattr(args, "machine", None) or "local"
        )
        plan = DryRunPlan(
            action=f"agent-machines {cmd}",
            tier=Tier.MUTATE,
            target=target,
            steps=(
                {
                    "step": cmd,
                    "required": bool(getattr(args, "required", False)),
                    "modules": list(getattr(args, "module", None) or []),
                },
            ),
        )
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0
    return None


def cmd_needs_dry_run_plan_only(args: argparse.Namespace) -> bool:
    return (
        bool(getattr(args, "explicit_dry_run", False))
        and str(getattr(args, "command", "") or "") == "installation-repair"
    )


def emit_machines_formatted(
    payload: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    *,
    raw_fmt: str,
    list_key: str | None = None,
    columns: Sequence[str] | None = None,
    dry_run_action: str | None = None,
    dry_run_target: str | None = None,
) -> None:
    """Emit structured ``agent-machines`` output in ``json``, ``jsonl``, or ``table`` format."""
    if raw_fmt == "json":
        if isinstance(payload, Mapping) and dry_run_action is not None:
            enriched = {
                **dict(payload),
                "dry_run": True,
                "tier": "MUTATE",
                "action": dry_run_action,
                "target": dry_run_target or "",
            }
            print(json.dumps(enriched, indent=2, sort_keys=True))
            return
        out_obj: object = dict(payload) if isinstance(payload, Mapping) else list(payload)
        print(json.dumps(out_obj, indent=2, sort_keys=True))
        return

    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    rows: list[Mapping[str, object]]
    if isinstance(payload, Mapping):
        if list_key is not None and isinstance(payload.get(list_key), list):
            rows = [item for item in payload[list_key] if isinstance(item, Mapping)]
        else:
            rows = [dict(payload)]
    else:
        rows = [dict(item) for item in payload]
    emit_records(rows, fmt=fmt, columns=columns)


def build_plan_step_rows(plan_dict: Mapping[str, Any]) -> list[dict[str, object]]:
    """Flatten ``plan_to_dict`` surfaces, modules, and resources into NDJSON/table rows."""
    scope = str(plan_dict.get("scope") or "")
    machine = str(plan_dict.get("machine") or "")
    drift_key = str(plan_dict.get("drift_key") or "")
    rows: list[dict[str, object]] = []
    for surf in plan_dict.get("surfaces") or ():
        if isinstance(surf, Mapping):
            rows.append(
                {
                    "kind": "surface",
                    "id": surf.get("key"),
                    "disposition": surf.get("disposition"),
                    "machine": machine,
                    "scope": scope,
                    "drift_key": drift_key,
                }
            )
    for mod in plan_dict.get("modules") or ():
        if isinstance(mod, Mapping):
            rows.append(
                {
                    "kind": "module",
                    "id": mod.get("name"),
                    "disposition": mod.get("authority_mode"),
                    "machine": machine,
                    "scope": scope,
                    "drift_key": drift_key,
                }
            )
    for res in plan_dict.get("resources") or ():
        if isinstance(res, Mapping):
            rows.append(
                {
                    "kind": "resource",
                    "id": f"{res.get('type')}:{res.get('id')}",
                    "disposition": res.get("summary"),
                    "machine": machine,
                    "scope": scope,
                    "drift_key": drift_key,
                }
            )
    return rows
