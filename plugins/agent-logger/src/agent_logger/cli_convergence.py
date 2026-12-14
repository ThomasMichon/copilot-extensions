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
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ENTRY_META_FIELDS = frozenset({"tripped", "enabled", "reason", "set_by", "set_at"})


def _parse_entry_meta(raw: object) -> dict[str, str] | None:
    if isinstance(raw, bool):
        return {} if raw else None
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"off", "tripped", "disabled", "paused"}:
            return {}
        if lowered in {"on", "enabled", "active", "normal"}:
            return None
        return {"reason": raw.strip()}
    if isinstance(raw, dict):
        if "tripped" in raw and raw["tripped"] is False:
            return None
        if "enabled" in raw and raw["enabled"] is True:
            return None
        meta: dict[str, str] = {}
        for field in ("reason", "set_by", "set_at"):
            val = raw.get(field)
            if isinstance(val, str) and val:
                meta[field] = val
        return meta
    return None


def _strip_yaml_comment(raw_line: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(raw_line):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == "#" and (idx == 0 or raw_line[idx - 1].isspace()):
            return raw_line[:idx].rstrip()
    return raw_line.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in inner:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
        elif ch in {"{", "["}:
            depth += 1
            buf.append(ch)
        elif ch in {"}", "]"}:
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced closing bracket in YAML flow collection")
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if quote is not None or depth != 0:
        raise ValueError("unterminated quote or nested YAML flow collection")
    if buf:
        items.append("".join(buf))
    return items


def _parse_yaml_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    lowered = val.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "~"}:
        return None
    if val.isdigit():
        return int(val)
    return val


def _parse_inline_flow(raw_val: str) -> object | None:
    val = raw_val.strip()
    if val.startswith("{"):
        if not val.endswith("}"):
            raise ValueError(f"unterminated YAML flow mapping: {val}")
        inner = val[1:-1].strip()
        out: dict[str, object] = {}
        if not inner:
            return out
        for pair in _split_flow_items(inner):
            if ":" not in pair:
                raise ValueError(f"invalid YAML flow mapping entry: {pair}")
            ik, iv = pair.split(":", 1)
            out[ik.strip().strip("\"'")] = _parse_yaml_value(iv)
        return out
    if val.startswith("["):
        if not val.endswith("]"):
            raise ValueError(f"unterminated YAML flow sequence: {val}")
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_value(item) for item in _split_flow_items(inner) if item.strip()]
    return None


def _parse_yaml_value(raw_val: str) -> object:
    flow = _parse_inline_flow(raw_val)
    return flow if flow is not None else _parse_yaml_scalar(raw_val)


def _parse_minimal_yaml(text: str) -> dict[str, object]:
    root: dict[str, object] = {}
    stack: list[
        tuple[int, dict[str, object] | list[object], tuple[dict[str, object], str] | None]
    ] = [(-1, root, None)]
    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        is_seq_item = stripped.startswith("- ") or stripped == "-"
        if is_seq_item:
            while len(stack) > 1 and (
                stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][2] is None)
            ):
                stack.pop()
        else:
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
        _, container, parent_ref = stack[-1]
        if is_seq_item:
            item_raw = stripped[2:].strip() if stripped.startswith("- ") else ""
            if isinstance(container, dict):
                if container or parent_ref is None:
                    raise ValueError("unexpected YAML sequence item inside non-empty mapping")
                p_dict, p_key = parent_ref
                seq: list[object] = []
                p_dict[p_key] = seq
                stack[-1] = (stack[-1][0], seq, parent_ref)
                container = seq
            container.append(_parse_yaml_value(item_raw) if item_raw else None)
            continue
        if ":" not in stripped or not isinstance(container, dict):
            raise ValueError(f"unsupported YAML line: {stripped}")
        raw_k, raw_v = stripped.split(":", 1)
        clean_k = raw_k.strip().strip("\"'")
        val_str = raw_v.strip()
        if not val_str:
            child: dict[str, object] = {}
            container[clean_k] = child
            stack.append((indent, child, (container, clean_k)))
        else:
            container[clean_k] = _parse_yaml_value(val_str)
    return root


def _flatten_subsystem_entries(
    mapping: Mapping[object, object], prefix: str = ""
) -> list[tuple[str, object]]:
    flattened: list[tuple[str, object]] = []
    for raw_k, raw_v in mapping.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            continue
        full_k = f"{prefix}.{raw_k.strip()}" if prefix else raw_k.strip()
        if isinstance(raw_v, dict) and raw_v and not (set(raw_v.keys()) & _ENTRY_META_FIELDS):
            flattened.extend(_flatten_subsystem_entries(raw_v, full_k))
        else:
            flattened.append((full_k, raw_v))
    return flattened


def _matches_subsystem_hierarchy(
    norm: str, active_keys: Mapping[str, Any] | frozenset[str]
) -> bool:
    if norm in active_keys:
        return True
    if _GUID_RE.match(norm) is not None:
        return False
    parts = norm.split(".")
    for idx in range(1, len(parts)):
        if ".".join(parts[:idx]) in active_keys:
            return True
    return False


def _table_tripped(data: dict[object, object], target: str, *, is_guid: bool) -> bool:
    if "contract" in data:
        contract = data["contract"]
        if (
            not isinstance(contract, dict)
            or contract.get("id") != "copilot-extensions.killswitch-table"
            or contract.get("version") != 1
        ):
            return False
    if is_guid:
        tripped_guids: dict[str, dict[str, str]] = {}
        raw_guids = data.get("tripped_guids", {})
        if isinstance(raw_guids, list):
            for item in raw_guids:
                if isinstance(item, str) and _GUID_RE.match(item.strip()) is not None:
                    tripped_guids[item.strip().lower()] = {}
        elif isinstance(raw_guids, dict):
            for k, v in raw_guids.items():
                if isinstance(k, str) and _GUID_RE.match(k.strip()) is not None:
                    meta = _parse_entry_meta(v)
                    if meta is not None:
                        tripped_guids[k.strip().lower()] = meta
        return target in tripped_guids
    subsystems: dict[str, dict[str, str]] = {}
    raw_subs = data.get("subsystems", {})
    if isinstance(raw_subs, list):
        for item in raw_subs:
            if isinstance(item, str) and _KEY_RE.match(item.strip()):
                subsystems[item.strip().lower()] = {}
    elif isinstance(raw_subs, dict):
        for k, v in _flatten_subsystem_entries(raw_subs):
            if not _KEY_RE.match(k):
                continue
            if v is False:
                subsystems[k.lower()] = {}
            elif v is True:
                continue
            else:
                meta = _parse_entry_meta(v)
                if meta is not None:
                    subsystems[k.lower()] = meta
    return _matches_subsystem_hierarchy(target, subsystems)


def _stdlib_tripped(key: str) -> bool:
    target = key.strip().lower()
    is_guid = _GUID_RE.match(target) is not None
    raw_env = os.environ.get("CE_KILLSWITCH", "").strip()
    if raw_env:
        tokens = frozenset(p.strip().lower() for p in re.split(r"[,;\s]+", raw_env) if p.strip())
        if (tokens & {"*", "all"}) or _matches_subsystem_hierarchy(target, tokens):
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
        stripped = text.lstrip()
        if stripped.startswith(("{", "[")):
            loaded: object = json.loads(text)
        else:
            if ":" not in text and text.strip():
                return False
            loaded = _parse_minimal_yaml(text)
    except (OSError, UnicodeError, ValueError):
        return False
    return isinstance(loaded, dict) and _table_tripped(loaded, target, is_guid=is_guid)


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


def _render_logger_table(doc: Any) -> None:
    """Render structured JSON results as readable human table rows."""
    if isinstance(doc, list):
        for item in doc:
            if isinstance(item, Mapping):
                print("  ".join(f"{k}={v}" for k, v in sorted(item.items())))
            else:
                print(item)
        return
    if isinstance(doc, Mapping):
        tenants = doc.get("tenants")
        if isinstance(tenants, list):
            if "machine" in doc:
                print(f"machine: {doc['machine']}")
            if not tenants:
                print("tenants: (none)")
                return
            for item in tenants:
                if isinstance(item, Mapping):
                    print("  ".join(f"{k}={v}" for k, v in sorted(item.items())))
                else:
                    print(item)
            return
        for k, v in sorted(doc.items()):
            val_str = json.dumps(v, sort_keys=True) if isinstance(v, (Mapping, list)) else str(v)
            print(f"{k}: {val_str}")
        return
    print(doc)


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
        tier = _TOP_PROC_TIERS.get(cmd, "MUTATE")
        target = str(
            getattr(args, "session_id", None)
            or getattr(args, "session", None)
            or "local-logger"
        )
        plan = {
            "ok": True,
            "dry_run": True,
            "action": f"agent-logger {label}",
            "tier": tier,
            "target": target,
            "reversible": tier != "DESTRUCTIVE",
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
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = int(func(args))
        except BaseException:
            captured = buf.getvalue()
            if captured:
                sys.stdout.write(captured)
            raise
        raw_out = buf.getvalue().strip()
        if raw_out:
            try:
                _render_logger_table(json.loads(raw_out))
            except ValueError:
                print(raw_out)
        return rc
    if hasattr(args, "json"):
        args.json = True
    if out_fmt == "json":
        return int(func(args))
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = int(func(args))
    except BaseException:
        captured = buf.getvalue()
        if captured:
            sys.stdout.write(captured)
        raise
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
