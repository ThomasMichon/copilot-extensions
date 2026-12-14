"""Wave 4F2 CLI convergence for ``agent-logger`` with standalone fallback."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

AGENT_LOGGER_CONVERGENCE_GUID = "3c7a9f15-4d82-4e63-8b20-5f1d8e4a6c93"

MIGRATION_MAP: dict[str, str] = {
    "check": "doctor",
    "show-config": "config",
    "org": "organization",
    "migrate": "config-migrate",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("config", "show"): "config",
    ("config", "doctor"): "doctor",
    ("config", "migrate"): "config-migrate",
    ("org", "show"): "organization",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "config --format jsonl",
    "doctor --format json",
    "chronicle status --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "config-migrate [--dry-run]",
    "annotate <session> --note <text> [--dry-run]",
    "chronicle tick [--dry-run]",
)

_TOP_DATA_VERBS: frozenset[str] = frozenset({"config", "doctor", "organization"})
_TOP_PROC_TIERS: dict[str, str] = {
    "config-migrate": "MUTATE",
    "annotate": "MUTATE",
}
_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def _entry_meta_tripped(raw: object, *, is_subsystem: bool) -> bool:
    if isinstance(raw, bool):
        return (not raw) if is_subsystem else raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"off", "tripped", "disabled", "paused"}:
            return True
        if lowered in {"on", "enabled", "active", "normal"}:
            return False
        return True
    if isinstance(raw, Mapping):
        return not (raw.get("tripped") is False or raw.get("enabled") is True)
    return False


def _parse_simple_yaml_sections(text: str) -> dict[object, object]:
    root: dict[object, object] = {}
    section_name: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            section_name = None
            if ":" in stripped:
                k, v = stripped.split(":", 1)
                clean_k = k.strip().strip("\"'").lower()
                if not v.strip():
                    section_name = clean_k
                    root[clean_k] = {}
                else:
                    val = v.strip().strip("\"'")
                    low = val.lower()
                    root[clean_k] = (
                        low in {"true", "yes", "on"}
                        if low in {"true", "yes", "on", "false", "no", "off"}
                        else val
                    )
            continue
        if section_name is None:
            continue
        cur = root.get(section_name)
        if stripped.startswith("- ") or stripped == "-":
            item = stripped[2:].strip().strip("\"'") if stripped.startswith("- ") else ""
            if isinstance(cur, dict) and not cur:
                cur = []
                root[section_name] = cur
            if isinstance(cur, list) and item:
                cur.append(item)
        elif ":" in stripped and isinstance(cur, dict):
            k, v = stripped.split(":", 1)
            val = v.strip().strip("\"'")
            low = val.lower()
            cur[k.strip().strip("\"'").lower()] = (
                low in {"true", "yes", "on"}
                if low in {"true", "yes", "on", "false", "no", "off"}
                else val
            )
    return root


def _stdlib_tripped(key: str) -> bool:
    target = key.strip().lower()
    is_guid = _GUID_RE.match(target) is not None
    raw_env = os.environ.get("CE_KILLSWITCH", "").strip()
    if raw_env:
        tokens = {p.strip().lower() for p in re.split(r"[,;\s]+", raw_env) if p.strip()}
        if "*" in tokens or "all" in tokens or target in tokens:
            return True
    override = os.environ.get("CE_KILLSWITCH_TABLE_FILE", "").strip()
    if override:
        table_file = Path(override).expanduser()
        if not table_file.is_absolute():
            return False
    else:
        durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
        base = Path(durable).expanduser() if durable else Path.home() / ".copilot-extensions"
        if not base.is_absolute():
            return False
        yaml_file = base / "killswitches.yaml"
        json_file = base / "killSwitches" / "killswitch-table.json"
        table_file = json_file if (json_file.is_file() and not yaml_file.is_file()) else yaml_file
    if not table_file.is_file():
        return False
    try:
        raw_bytes = table_file.read_bytes()
        if len(raw_bytes) > 65536:
            return False
        text = raw_bytes.decode("utf-8-sig")
        loaded: object = (
            json.loads(text)
            if text.lstrip().startswith("{")
            else _parse_simple_yaml_sections(text)
        )
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(loaded, Mapping):
        return False
    section_key = "tripped_guids" if is_guid else "subsystems"
    section = loaded.get(section_key)
    if isinstance(section, list):
        return target in {str(x).strip().lower() for x in section if isinstance(x, str)}
    if isinstance(section, Mapping):
        for raw_k, raw_v in section.items():
            if isinstance(raw_k, str) and raw_k.strip().lower() == target:
                return _entry_meta_tripped(raw_v, is_subsystem=not is_guid)
    if target in loaded:
        return _entry_meta_tripped(loaded[target], is_subsystem=not is_guid)
    return False


def convergence_enabled() -> bool:
    """Return True unless ``agent-logger`` subsystem or Wave 4F2 GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(ks.tripped("agent-logger") or ks.tripped(AGENT_LOGGER_CONVERGENCE_GUID))
    except ModuleNotFoundError:
        return not (
            _stdlib_tripped("agent-logger") or _stdlib_tripped(AGENT_LOGGER_CONVERGENCE_GUID)
        )


def _emit_relearn_card(verb: str, canonical: str) -> None:
    try:
        core = importlib.import_module("agent_cli_core")
        card, _ = core.format_relearn_card(
            "agent-logger",
            verb,
            known_verbs=("config", "doctor", "organization", "chronicle", "catalog", "tenants"),
            migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
            data_examples=DATA_EXAMPLES,
            proc_examples=PROC_EXAMPLES,
        )
        print(card, file=sys.stderr)
    except ModuleNotFoundError:
        print(
            f"[CLI-RELEARN] `agent-logger {verb}` moved to `agent-logger {canonical}`.",
            file=sys.stderr,
        )


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or not convergence_enabled():
        return None if argv is None else raw
    idx = next((i for i, t in enumerate(raw) if not t.startswith("-")), len(raw))
    if idx >= len(raw):
        return None if argv is None else raw
    first = raw[idx]
    rewritten: list[str] | None = None
    if (idx + 1) < len(raw):
        mapped = _NOUN_VERB_MAP.get((first, raw[idx + 1]))
        if mapped is not None:
            rewritten = [*raw[:idx], mapped, *raw[idx + 2 :]]
    if rewritten is None and first in MIGRATION_MAP:
        canonical = MIGRATION_MAP[first]
        _emit_relearn_card(first, canonical)
        rewritten = [*raw[:idx], canonical, *raw[idx + 1 :]]
    if rewritten is None:
        return None if argv is None else raw
    if argv is None:
        sys.argv[1:] = rewritten
        return None
    return rewritten


def _find_nested_subparsers(
    parent: argparse.ArgumentParser,
) -> argparse._SubParsersAction[argparse.ArgumentParser] | None:
    return next(
        (a for a in parent._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )


def augment_logger_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach ``--format`` and ``--dry-run`` onto ``agent-logger`` subcommands."""
    for verb in _TOP_DATA_VERBS:
        sp = sub.choices.get(verb)
        if sp is not None:
            sp.add_argument(
                "--format",
                dest="out_format",
                choices=("table", "json", "jsonl"),
                default=None,
                help="[DATA] output format: table, json, or jsonl (NDJSON)",
            )
    for verb in _TOP_PROC_TIERS:
        sp = sub.choices.get(verb)
        if sp is not None:
            sp.add_argument(
                "--dry-run",
                action="store_true",
                default=False,
                help="[PROC] preview mutation plan as JSON without side effects",
            )
    chron = sub.choices.get("chronicle")
    if chron is not None:
        chron_sub = _find_nested_subparsers(chron)
        if chron_sub is not None:
            for c_data in ("status", "scan"):
                cp = chron_sub.choices.get(c_data)
                if cp is not None:
                    cp.add_argument(
                        "--format",
                        dest="out_format",
                        choices=("table", "json", "jsonl"),
                        default=None,
                    )
            ctick = chron_sub.choices.get("tick")
            if ctick is not None:
                ctick.add_argument("--dry-run", action="store_true", default=False)
    tenants = sub.choices.get("tenants")
    if tenants is not None:
        t_sub = _find_nested_subparsers(tenants)
        if t_sub is not None and "list" in t_sub.choices:
            t_sub.choices["list"].add_argument(
                "--format",
                dest="out_format",
                choices=("table", "json", "jsonl"),
                default=None,
            )


def dispatch_logger_command(args: argparse.Namespace) -> int:
    """Execute ``args.func(args)`` honoring ``--dry-run``, ``--format``, and KillSwitch."""
    cmd = str(getattr(args, "command", "") or "")
    chron_cmd = str(getattr(args, "chronicle_command", "") or "")
    is_dry_proc = cmd in _TOP_PROC_TIERS or (cmd == "chronicle" and chron_cmd == "tick")
    if bool(getattr(args, "dry_run", False)) and is_dry_proc:
        label = f"{cmd} {chron_cmd}".strip()
        if not convergence_enabled():
            print(f"agent-logger {label}: --dry-run is disabled by killswitch", file=sys.stderr)
            return 2
        plan = {
            "dry_run": True,
            "action": f"agent-logger {label}",
            "tier": _TOP_PROC_TIERS.get(cmd, "MUTATE"),
            "target": str(getattr(args, "session", None) or "local-logger"),
            "steps": [{"step": f"logger-{label.replace(' ', '-')}"}],
            "warnings": [],
        }
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    func: Callable[[argparse.Namespace], int] = args.func
    out_fmt = getattr(args, "out_format", None)
    if out_fmt is None:
        return int(func(args))
    if not convergence_enabled():
        print("agent-logger: --format is disabled by killswitch", file=sys.stderr)
        return 2
    if out_fmt == "table":
        if hasattr(args, "json"):
            args.json = False
        return int(func(args))
    if hasattr(args, "json"):
        args.json = True
    if out_fmt == "json":
        return int(func(args))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = int(func(args))
    raw_out = buf.getvalue().strip()
    if raw_out:
        try:
            doc: Any = json.loads(raw_out)
            if isinstance(doc, list):
                for item in doc:
                    print(json.dumps(item, sort_keys=True))
            else:
                print(json.dumps(doc, sort_keys=True))
        except ValueError:
            for ln in raw_out.splitlines():
                if ln.strip():
                    print(json.dumps({"line": ln.strip()}, sort_keys=True))
    return rc
