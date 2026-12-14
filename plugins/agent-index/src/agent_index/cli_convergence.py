"""Wave 4F2 CLI convergence for ``agent-index`` with standalone fallback."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import re
import sys
import weakref
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

AGENT_INDEX_CONVERGENCE_GUID = "8a5f1c39-2e74-4b91-9d42-1c6e7b3a9f58"

MIGRATION_MAP: dict[str, str] = {
    "query": "search",
    "reindex": "index",
    "find-similar": "similar",
    "info": "status",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("index", "search"): "search",
    ("index", "status"): "status",
    ("index", "clusters"): "clusters",
    ("service", "start"): "start",
    ("service", "stop"): "stop",
    ("service", "deploy"): "deploy",
    ("service", "restart"): "restart",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "search <query> --format jsonl",
    "clusters --format jsonl",
    "status --format json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "index [--source <name>] [--full] [--dry-run]",
    "deploy [--dry-run]",
    "stop [--dry-run]",
)

_DATA_VERBS: frozenset[str] = frozenset(
    {"status", "search", "similar", "clusters", "role", "capability"}
)
_PROC_TIERS: dict[str, str] = {
    "index": "MUTATE",
    "deploy": "MUTATE",
    "stop": "DESTRUCTIVE",
    "restart": "MUTATE",
    "setup": "MUTATE",
}
_BYPASS_VERBS: frozenset[str] = frozenset(
    {"mcp", "index-worker", "__cell-start", "start", "serve"}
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
    """Return True unless ``agent-index`` subsystem or Wave 4F2 GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(ks.tripped("agent-index") or ks.tripped(AGENT_INDEX_CONVERGENCE_GUID))
    except ModuleNotFoundError:
        return not (
            _stdlib_tripped("agent-index") or _stdlib_tripped(AGENT_INDEX_CONVERGENCE_GUID)
        )


def _emit_relearn_card(verb: str, canonical: str) -> None:
    try:
        core = importlib.import_module("agent_cli_core")
        card, _ = core.format_relearn_card(
            "agent-index",
            verb,
            known_verbs=("status", "search", "similar", "clusters", "index", "deploy", "stop"),
            migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
            data_examples=DATA_EXAMPLES,
            proc_examples=PROC_EXAMPLES,
        )
        print(card, file=sys.stderr)
    except ModuleNotFoundError:
        print(
            f"[CLI-RELEARN] `agent-index {verb}` moved to `agent-index {canonical}`.",
            file=sys.stderr,
        )


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    first = next((t for t in tokens if not t.startswith("-")), "")
    if first in _BYPASS_VERBS:
        return tokens
    idx = next((i for i, t in enumerate(tokens) if not t.startswith("-")), len(tokens))
    if idx >= len(tokens):
        return tokens
    if (idx + 1) < len(tokens):
        mapped = _NOUN_VERB_MAP.get((tokens[idx], tokens[idx + 1]))
        if mapped is not None:
            return [*tokens[:idx], mapped, *tokens[idx + 2 :]]
    if tokens[idx] in MIGRATION_MAP:
        canonical = MIGRATION_MAP[tokens[idx]]
        _emit_relearn_card(tokens[idx], canonical)
        return [*tokens[:idx], canonical, *tokens[idx + 1 :]]
    return tokens


_AUGMENTED_PARSERS: weakref.WeakSet[argparse.ArgumentParser] = weakref.WeakSet()


def _augment_subparsers(parser: argparse.ArgumentParser) -> None:
    if parser in _AUGMENTED_PARSERS:
        return
    _AUGMENTED_PARSERS.add(parser)
    sub_action = next(
        (a for a in parser._actions if isinstance(a, argparse._SubParsersAction)),
        None,
    )
    if sub_action is None:
        return
    for verb in _DATA_VERBS:
        sp = sub_action.choices.get(verb)
        if sp is not None:
            sp.add_argument(
                "--format",
                dest="out_format",
                choices=("table", "json", "jsonl"),
                default=None,
                help="[DATA] output format: table, json, or jsonl (NDJSON)",
            )
    for verb in _PROC_TIERS:
        sp = sub_action.choices.get(verb)
        if sp is not None:
            sp.add_argument(
                "--dry-run",
                action="store_true",
                default=False,
                help="[PROC] preview mutation plan as JSON without side effects",
            )


def _wrap_parsed_namespace(ns: argparse.Namespace) -> argparse.Namespace:
    orig_func: Callable[[argparse.Namespace], int] | None = getattr(ns, "func", None)
    if orig_func is None:
        return ns
    orig_cmd = str(getattr(ns, "command", "") or "")
    has_dry_run = bool(getattr(ns, "dry_run", False)) and orig_cmd in _PROC_TIERS
    out_fmt = getattr(ns, "out_format", None)
    if not has_dry_run and out_fmt is None:
        return ns

    if has_dry_run:
        # Prevent remote SSH delegation or server-venv handoff before dry-run handler executes:
        ns.command = f"__dry_run_{orig_cmd}"

        def _dry_run_func(parsed_args: argparse.Namespace) -> int:
            if not convergence_enabled():
                print(
                    f"agent-index {orig_cmd}: --dry-run is disabled by killswitch",
                    file=sys.stderr,
                )
                return 2
            step: dict[str, object] = {"step": f"index-{orig_cmd}"}
            if getattr(parsed_args, "source", None):
                step["source"] = str(parsed_args.source)
            if getattr(parsed_args, "full", False):
                step["full"] = True
            plan = {
                "dry_run": True,
                "action": f"agent-index {orig_cmd}",
                "tier": _PROC_TIERS[orig_cmd],
                "target": str(getattr(parsed_args, "source", None) or "local-index"),
                "steps": [step],
                "warnings": [],
            }
            print(json.dumps(plan, indent=2, sort_keys=True))
            return 0

        ns.func = _dry_run_func
        return ns

    def _formatted_func(parsed_args: argparse.Namespace) -> int:
        if not convergence_enabled():
            print("agent-index: --format is disabled by killswitch", file=sys.stderr)
            return 2
        if out_fmt == "table":
            if hasattr(parsed_args, "json"):
                parsed_args.json = False
            return int(orig_func(parsed_args))
        if hasattr(parsed_args, "json"):
            parsed_args.json = True
        if out_fmt == "json":
            return int(orig_func(parsed_args))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = int(orig_func(parsed_args))
        raw_out = buf.getvalue().strip()
        if raw_out:
            try:
                doc: Any = json.loads(raw_out)
                if isinstance(doc, Mapping) and isinstance(doc.get("hits"), list):
                    for hit in doc["hits"]:
                        print(json.dumps(hit, sort_keys=True))
                elif isinstance(doc, Mapping) and isinstance(doc.get("clusters"), list):
                    for cl in doc["clusters"]:
                        print(json.dumps(cl, sort_keys=True))
                elif isinstance(doc, list):
                    for item in doc:
                        print(json.dumps(item, sort_keys=True))
                else:
                    print(json.dumps(doc, sort_keys=True))
            except ValueError:
                print(raw_out)
        return rc

    # Keep local formatting in-process unless unconfigured:
    ns.func = _formatted_func
    return ns


def install_parser_convergence(parser: argparse.ArgumentParser) -> None:
    """Install lazy subparser augmentation and argv rewriting onto ``parser``."""
    orig_parse_args = parser.parse_args

    def _converged_parse_args(
        args: Sequence[str] | None = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        _augment_subparsers(parser)
        if args is None:
            raw = list(sys.argv[1:])
            rewritten = _rewrite_tokens(raw)
            if rewritten != raw:
                sys.argv[1:] = rewritten
            parsed = orig_parse_args(rewritten, namespace)
        else:
            rewritten_list = _rewrite_tokens(list(args))
            parsed = orig_parse_args(rewritten_list, namespace)
        return _wrap_parsed_namespace(parsed)

    parser.__dict__["parse_args"] = _converged_parse_args
