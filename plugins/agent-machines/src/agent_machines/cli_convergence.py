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
        if verb == "discover" and isinstance(parsed, Mapping):
            emit_machines_formatted(
                parsed,
                raw_fmt=eff_fmt,
                list_key="repos",
                columns=("repo", "enabled", "path"),
            )
            return rc
        if verb == "doctor" and isinstance(parsed, Mapping):
            if eff_fmt == "json":
                emit_machines_formatted(parsed, raw_fmt="json")
                return rc
            emit_machines_formatted(
                build_doctor_rows(parsed),
                raw_fmt=eff_fmt,
                columns=(
                    "record_type",
                    "repo",
                    "status",
                    "ok",
                    "level",
                    "code",
                    "message",
                    "remediation",
                    "path",
                ),
            )
            return rc
        if verb == "validate" and isinstance(parsed, list):
            rows = [item for item in parsed if isinstance(item, Mapping)]
            emit_machines_formatted(rows, raw_fmt=eff_fmt, columns=("level", "code", "message"))
            return rc
        if verb == "restore" and isinstance(parsed, Mapping) and eff_fmt != "json":
            emit_machines_formatted(
                build_restore_result_rows(parsed),
                raw_fmt=eff_fmt,
                columns=("record_type", "type", "id", "action", "status", "changed", "detail"),
            )
            return rc
        if isinstance(parsed, Mapping):
            emit_machines_formatted(
                parsed,
                raw_fmt=eff_fmt,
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
        return _plan_installation_repair_dry_run(args)
    return None


def _plan_installation_repair_dry_run(args: argparse.Namespace) -> int:
    from pathlib import Path

    from agent_cli_core import DryRunPlan, Tier

    from .installation_repair import plan_repair
    from .installation_repair_admission import RepairAdmissionError

    if getattr(args, "confirm_restart", None) is not None or getattr(
        args, "confirm_cleanup", None
    ) is not None:
        print(
            "agent-machines installation-repair: "
            "--dry-run cannot be combined with confirmation flags",
            file=sys.stderr,
        )
        return 2
    project_root = Path(getattr(args, "project_root", Path.cwd()))
    req_flag = bool(getattr(args, "required", False))
    raw_modules = list(getattr(args, "module", None) or [])
    try:
        planned = plan_repair(
            project_root,
            modules=raw_modules,
            required=req_flag,
        )
    except (RepairAdmissionError, ValueError, OSError) as exc:
        print(f"agent-machines installation-repair: {exc}", file=sys.stderr)
        return 1
    selected_ids = [module.qualified_id for module in planned.selected]
    plan = DryRunPlan(
        action="agent-machines installation-repair",
        tier=Tier.MUTATE,
        target=str(planned.project_root),
        steps=(
            {
                "step": "installation-repair",
                "projectRoot": str(planned.project_root),
                "platform": planned.platform.value,
                "required": req_flag,
                "selected": selected_ids,
                "available": list(planned.available),
                "planDigest": planned.plan_digest,
            },
        ),
    )
    out_payload: dict[str, object] = {
        **plan.to_dict(),
        "planDigest": planned.plan_digest,
        "selected": selected_ids,
        "available": list(planned.available),
        "requiredSelection": req_flag,
        "platform": planned.platform.value,
        "projectRoot": str(planned.project_root),
    }
    print(json.dumps(out_payload, indent=2, sort_keys=True))
    return 0


def build_restore_result_rows(payload: Mapping[str, Any]) -> list[dict[str, object]]:
    """Flatten ``restore_result_to_dict`` surfaces, resources, modules, and overall summary."""
    rows: list[dict[str, object]] = []
    surfaces_count = 0
    resources_count = 0
    modules_count = 0
    failed_count = 0
    deferred_count = 0

    for surf in payload.get("surfaces") or ():
        if not isinstance(surf, Mapping):
            continue
        surfaces_count += 1
        skipped = surf.get("skipped_reason")
        changed = bool(surf.get("changed", False))
        status = "skipped" if skipped else ("changed" if changed else "ok")
        action = "skip" if skipped else ("write" if changed else "none")
        detail = str(skipped or surf.get("file") or "")
        rows.append(
            {
                **dict(surf),
                "record_type": "surface",
                "type": "surface",
                "id": surf.get("surface", ""),
                "action": action,
                "status": status,
                "changed": changed,
                "detail": detail,
            }
        )

    for res in payload.get("resources") or ():
        if not isinstance(res, Mapping):
            continue
        resources_count += 1
        res_status = str(res.get("status") or "")
        if res_status in {"error", "blocked"}:
            failed_count += 1
        elif res_status == "deferred":
            deferred_count += 1
        rows.append({**dict(res), "record_type": "resource"})

    for mod in payload.get("modules") or ():
        if not isinstance(mod, Mapping):
            continue
        modules_count += 1
        rc = mod.get("returncode")
        skipped = mod.get("skipped_reason")
        ran = bool(mod.get("ran", False))
        dry_run = bool(mod.get("dry_run", False))
        if skipped is not None:
            mod_status = "skipped"
            mod_action = "skip"
            mod_detail = str(skipped)
        elif isinstance(rc, int) and rc != 0:
            mod_status = "error"
            mod_action = "run"
            failed_count += 1
            tail = str(mod.get("stderr_tail") or mod.get("stdout_tail") or "").strip()
            mod_detail = f"exit {rc}: {tail}" if tail else f"exit {rc}"
        elif dry_run and not ran:
            mod_status = "planned"
            mod_action = "plan"
            mod_detail = str(mod.get("source_repo") or "")
        else:
            mod_status = "ok"
            mod_action = "run" if ran else "none"
            mod_detail = str(mod.get("stdout_tail") or mod.get("source_repo") or "").strip()
        rows.append(
            {
                **dict(mod),
                "record_type": "module",
                "type": "module",
                "id": mod.get("name", ""),
                "action": mod_action,
                "status": mod_status,
                "changed": bool(ran and not dry_run and rc == 0),
                "detail": mod_detail,
            }
        )

    ok = bool(payload.get("ok", failed_count == 0))
    deferred = bool(payload.get("deferred", deferred_count > 0))
    summary_status = "deferred" if deferred else ("ok" if ok else "error")
    plan_obj = payload.get("plan")
    machine_id = (
        str(plan_obj.get("machine") or "restore")
        if isinstance(plan_obj, Mapping)
        else "restore"
    )
    rows.append(
        {
            "record_type": "summary",
            "type": "summary",
            "id": machine_id,
            "action": "restore",
            "status": summary_status,
            "changed": any(bool(r.get("changed")) for r in rows),
            "ok": ok,
            "deferred": deferred,
            "surfaces": surfaces_count,
            "resources": resources_count,
            "modules": modules_count,
            "failed": failed_count,
            "deferred_count": deferred_count,
            "detail": (
                f"ok={ok} deferred={deferred} "
                f"surfaces={surfaces_count} resources={resources_count} "
                f"modules={modules_count} failed={failed_count}"
            ),
        }
    )
    return rows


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


def build_doctor_rows(payload: Mapping[str, Any]) -> list[dict[str, object]]:
    """Flatten ``doctor`` repos, per-repo findings, and top-level advisories."""
    rows: list[dict[str, object]] = []
    for repo_item in payload.get("repos") or ():
        if not isinstance(repo_item, Mapping):
            continue
        repo_name = str(repo_item.get("repo") or "")
        repo_path = str(repo_item.get("path") or "")
        repo_status = str(repo_item.get("status") or "")
        repo_ok = bool(repo_item.get("ok", True))
        pkg_count = repo_item.get("package_count", 0)
        rows.append(
            {
                **dict(repo_item),
                "record_type": "repo",
                "repo": repo_name,
                "status": repo_status,
                "ok": repo_ok,
                "level": "ok" if repo_ok else "error",
                "code": repo_status,
                "message": f"{pkg_count} applicable package(s)",
                "remediation": "",
                "path": repo_path,
            }
        )
        for finding in repo_item.get("findings") or ():
            if not isinstance(finding, Mapping):
                continue
            level = str(finding.get("level") or "")
            rows.append(
                {
                    **dict(finding),
                    "record_type": "finding",
                    "repo": repo_name,
                    "status": repo_status,
                    "ok": False if level == "error" else repo_ok,
                    "level": level,
                    "code": str(finding.get("code") or ""),
                    "message": str(finding.get("message") or ""),
                    "remediation": str(finding.get("remediation") or ""),
                    "path": repo_path,
                }
            )
    for warning in payload.get("machine_identity_warnings") or ():
        rows.append(
            {
                "record_type": "advisory",
                "repo": "",
                "status": "advisory",
                "ok": True,
                "level": "advisory",
                "code": "machine-topology",
                "message": str(warning),
                "remediation": "",
                "path": "",
            }
        )
    for advisory in payload.get("storage_advisories") or ():
        if not isinstance(advisory, Mapping):
            continue
        rows.append(
            {
                **dict(advisory),
                "record_type": "storage_advisory",
                "repo": "",
                "status": "advisory",
                "ok": True,
                "level": "advisory",
                "code": str(advisory.get("code") or ""),
                "message": str(advisory.get("message") or ""),
                "remediation": str(advisory.get("remediation") or ""),
                "path": str(advisory.get("path") or ""),
            }
        )
    return rows

