"""Wave 4F2 CLI convergence for ``budget-guidance`` with standalone fallback."""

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

BUDGET_GUIDANCE_CONVERGENCE_GUID = "1b6d4e92-8c35-4a70-9f14-3e8a2c5d7b01"

MIGRATION_MAP: dict[str, str] = {
    "posture": "status",
    "check": "status",
    "inspect-quota": "quota",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("budget", "status"): "status",
    ("budget", "quota"): "quota",
    ("quota", "inspect"): "quota",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "status --format jsonl",
    "status --format json",
    "quota --capture <file> --session-id <id> --format jsonl",
)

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


def _yaml_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    lowered = val.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    return val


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
                    root[clean_k] = _yaml_scalar(v)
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
            cur[k.strip().strip("\"'").lower()] = _yaml_scalar(v) if v.strip() else {}
    return root


def _table_tripped(data: Mapping[object, object], target: str, *, is_guid: bool) -> bool:
    section_key = "tripped_guids" if is_guid else "subsystems"
    section = data.get(section_key)
    if isinstance(section, list):
        return target in {str(x).strip().lower() for x in section if isinstance(x, str)}
    if isinstance(section, Mapping):
        for raw_k, raw_v in section.items():
            if isinstance(raw_k, str) and raw_k.strip().lower() == target:
                return _entry_meta_tripped(raw_v, is_subsystem=not is_guid)
    if target in data:
        return _entry_meta_tripped(data[target], is_subsystem=not is_guid)
    return False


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
        if durable:
            base = Path(durable).expanduser()
            if not base.is_absolute():
                return False
        else:
            base = Path.home() / ".copilot-extensions"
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
    return isinstance(loaded, Mapping) and _table_tripped(loaded, target, is_guid=is_guid)


def convergence_enabled() -> bool:
    """Return True unless ``budget-guidance`` subsystem or Wave 4F2 GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(
            ks.tripped("budget-guidance") or ks.tripped(BUDGET_GUIDANCE_CONVERGENCE_GUID)
        )
    except ModuleNotFoundError:
        return not (
            _stdlib_tripped("budget-guidance") or _stdlib_tripped(BUDGET_GUIDANCE_CONVERGENCE_GUID)
        )


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            return len(tokens)
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return len(tokens)


def _emit_relearn_card(verb: str, canonical: str) -> None:
    try:
        core = importlib.import_module("agent_cli_core")
        card, _ = core.format_relearn_card(
            "budget-guidance",
            verb,
            known_verbs=("status", "quota", "version"),
            migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
            data_examples=DATA_EXAMPLES,
            proc_examples=(),
        )
        print(card, file=sys.stderr)
    except ModuleNotFoundError:
        print(
            f"[CLI-RELEARN] `budget-guidance {verb}` moved to `budget-guidance {canonical}`.",
            file=sys.stderr,
        )


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw or not convergence_enabled():
        return None if argv is None else raw
    idx = _find_verb_index(raw)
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


def augment_budget_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach ``--format {table,json,jsonl}`` onto ``status`` and ``quota``."""
    for verb in ("status", "quota"):
        sub = subparsers.choices.get(verb)
        if sub is not None:
            sub.add_argument(
                "--format",
                dest="out_format",
                choices=("table", "json", "jsonl"),
                default=None,
                help="[DATA] output format: table, json, or jsonl (NDJSON)",
            )


def dispatch_budget_command(args: argparse.Namespace) -> int:
    """Execute ``args.handler(args)`` honoring ``--format`` and KillSwitch gating."""
    out_fmt = getattr(args, "out_format", None)
    handler: Callable[[argparse.Namespace], int] = args.handler
    if out_fmt is None:
        return int(handler(args))
    if not convergence_enabled():
        print("budget-guidance: --format is disabled by killswitch", file=sys.stderr)
        return 2
    if out_fmt == "table":
        args.json = False
        return int(handler(args))
    if out_fmt == "json":
        args.json = True
        return int(handler(args))
    buf = io.StringIO()
    args.json = True
    with contextlib.redirect_stdout(buf):
        rc = int(handler(args))
    rendered = buf.getvalue().strip()
    if rendered:
        try:
            parsed: Any = json.loads(rendered)
            if isinstance(parsed, list):
                for item in parsed:
                    print(json.dumps(item, sort_keys=True))
            else:
                print(json.dumps(parsed, sort_keys=True))
        except ValueError:
            print(rendered)
    return rc
