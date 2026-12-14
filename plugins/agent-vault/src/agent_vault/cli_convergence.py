"""Wave 4F2 CLI convergence for ``agent-vault`` (metadata-only, secret-safe)."""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

AGENT_VAULT_CONVERGENCE_GUID = "a4d82f61-5b39-4e17-8c93-2f7b6e1d4a82"

MIGRATION_MAP: dict[str, str] = {
    "find": "search",
    "status": "ping",
    "delete": "remove",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("entry", "list"): "list",
    ("entry", "search"): "search",
    ("entry", "show"): "show",
    ("entry", "add"): "add",
    ("entry", "remove"): "remove",
    ("entry", "move"): "move",
    ("cache", "status"): "cache-status",
    ("cache", "clear"): "cache-clear",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "list --format jsonl",
    "search <query> --format jsonl",
    "cache-status --format json",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "add <entry> [--dry-run]",
    "remove <entry> [--dry-run]",
    "cache-clear [--dry-run]",
)

_DATA_VERBS: frozenset[str] = frozenset(
    {"list", "ls", "search", "which", "ping", "cache-status", "kek-list"}
)
_PROC_TIERS: dict[str, str] = {
    "add": "MUTATE",
    "remove": "DESTRUCTIVE",
    "rm": "DESTRUCTIVE",
    "move": "MUTATE",
    "mv": "MUTATE",
    "lock": "SAFE",
    "stop": "DESTRUCTIVE",
    "cache-clear": "DESTRUCTIVE",
    "cache-populate": "MUTATE",
}
_PASSTHROUGH_VERBS: frozenset[str] = frozenset(
    {
        "invocation-contract",
        "__source-start",
        "curl",
        "get",
        "set-password",
        "unseal",
        "git-credential",
    }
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
                    val = v.strip().strip("\"'").lower()
                    root[clean_k] = (
                        val in {"true", "yes", "on"}
                        if val in {"true", "yes", "on", "false", "no", "off"}
                        else v.strip().strip("\"'")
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
    """Return True unless ``agent-vault`` subsystem or Wave 4F2 GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(ks.tripped("agent-vault") or ks.tripped(AGENT_VAULT_CONVERGENCE_GUID))
    except ModuleNotFoundError:
        return not (
            _stdlib_tripped("agent-vault") or _stdlib_tripped(AGENT_VAULT_CONVERGENCE_GUID)
        )


def _record_vault_artifact(entry_path: str) -> None:
    job_id = os.environ.get("CE_JOB_ID", "").strip()
    if not job_id or not entry_path or not convergence_enabled():
        return
    try:
        core = importlib.import_module("agent_cli_core")
        core.record_emergent_artifact("vault-entry", entry_path, metadata={"entry": entry_path})
        return
    except ModuleNotFoundError:
        pass
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    base = Path(durable).expanduser() if durable else Path.home() / ".copilot-extensions"
    db_path = base / "jobs.sqlite3"
    with contextlib.suppress(OSError, sqlite3.Error):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS job_artifacts ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL, "
                "kind TEXT NOT NULL, ref TEXT NOT NULL, metadata_json TEXT NOT NULL, "
                "recorded_at REAL NOT NULL)"
            )
            conn.execute(
                "INSERT INTO job_artifacts (job_id, kind, ref, metadata_json, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    job_id,
                    "vault-entry",
                    entry_path,
                    json.dumps({"entry": entry_path}),
                    time.time(),
                ),
            )
            conn.commit()


def _emit_relearn_card(verb: str, canonical: str) -> None:
    try:
        core = importlib.import_module("agent_cli_core")
        card, _ = core.format_relearn_card(
            "agent-vault",
            verb,
            known_verbs=("list", "search", "show", "add", "remove", "move", "ping", "which"),
            migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
            data_examples=DATA_EXAMPLES,
            proc_examples=PROC_EXAMPLES,
        )
        print(card, file=sys.stderr)
    except ModuleNotFoundError:
        print(
            f"[CLI-RELEARN] `agent-vault {verb}` moved to `agent-vault {canonical}`.",
            file=sys.stderr,
        )


def _extract_format_option(tokens: list[str]) -> tuple[str | None, list[str], bool]:
    out_fmt: str | None = None
    cleaned: list[str] = []
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            cleaned.extend(tokens[idx:])
            break
        if tok == "--format":
            if idx + 1 >= len(tokens):
                return None, tokens, False
            out_fmt = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("--format="):
            out_fmt = tok.split("=", 1)[1]
            idx += 1
            continue
        cleaned.append(tok)
        idx += 1
    if out_fmt is not None and out_fmt not in {"table", "json", "jsonl"}:
        return out_fmt, cleaned, False
    return out_fmt, cleaned, True


def run_converged_vault_invocation(
    command: Callable[[list[str]], int | None],
    remaining: list[str],
) -> int | None:
    """Apply ``agent-vault`` CLI convergence without exposing or caching secrets."""
    if not remaining:
        return command(remaining)
    first_non_opt = next((t for t in remaining if not t.startswith("-")), "")
    if first_non_opt in _PASSTHROUGH_VERBS:
        return command(remaining)

    tokens = list(remaining)
    if convergence_enabled() and tokens and not tokens[0].startswith("-"):
        if len(tokens) >= 2 and (tokens[0], tokens[1]) in _NOUN_VERB_MAP:
            tokens = [_NOUN_VERB_MAP[(tokens[0], tokens[1])], *tokens[2:]]
        elif tokens[0] in MIGRATION_MAP:
            canonical = MIGRATION_MAP[tokens[0]]
            _emit_relearn_card(tokens[0], canonical)
            tokens = [canonical, *tokens[1:]]

    verb = tokens[0] if tokens and not tokens[0].startswith("-") else ""
    pre_sep = tokens[: tokens.index("--")] if "--" in tokens else tokens

    if "--dry-run" in pre_sep and verb in _PROC_TIERS:
        if not convergence_enabled():
            print(f"agent-vault {verb}: --dry-run is disabled by killswitch", file=sys.stderr)
            return 2
        positionals = [t for t in pre_sep[1:] if not t.startswith("-")]
        target_entry = positionals[0] if positionals else verb
        plan = {
            "dry_run": True,
            "action": f"agent-vault {verb}",
            "tier": _PROC_TIERS[verb],
            "target": target_entry,
            "steps": [{"step": f"vault-{verb}", "target": target_entry}],
            "warnings": [],
        }
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    is_vault_list = len(tokens) >= 2 and tokens[0] == "vault" and tokens[1] == "list"
    if verb in _DATA_VERBS or is_vault_list:
        out_fmt, stripped, valid_fmt = _extract_format_option(tokens)
        if not valid_fmt:
            print(
                f"agent-vault: invalid --format {out_fmt!r} (choose from table, json, jsonl)",
                file=sys.stderr,
            )
            return 2
        if out_fmt is not None:
            if not convergence_enabled():
                print("agent-vault: --format is disabled by killswitch", file=sys.stderr)
                return 2
            if out_fmt == "table":
                no_json = [t for t in stripped if t != "--json"]
                return command(no_json)
            with_json = stripped if "--json" in stripped else [*stripped, "--json"]
            if out_fmt == "json":
                return command(with_json)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = command(with_json)
            raw_out = buf.getvalue().strip()
            if raw_out:
                try:
                    parsed: Any = json.loads(raw_out)
                    if isinstance(parsed, list):
                        for row in parsed:
                            print(
                                json.dumps(
                                    row if isinstance(row, Mapping) else {"entry": row},
                                    sort_keys=True,
                                )
                            )
                    elif isinstance(parsed, Mapping) and isinstance(parsed.get("entries"), list):
                        for row in parsed["entries"]:
                            print(
                                json.dumps(
                                    row if isinstance(row, Mapping) else {"entry": row},
                                    sort_keys=True,
                                )
                            )
                    else:
                        print(json.dumps(parsed, sort_keys=True))
                except ValueError:
                    for ln in raw_out.splitlines():
                        if ln.strip():
                            print(json.dumps({"value": ln.strip()}, sort_keys=True))
            return rc

    rc_final = command(tokens)
    if (rc_final in (0, None)) and verb == "add":
        pos = [t for t in pre_sep[1:] if not t.startswith("-")]
        if pos:
            _record_vault_artifact(pos[0])
    elif (
        rc_final in (0, None)
        and len(tokens) >= 3
        and tokens[0] == "ssh-key"
        and tokens[1] == "prepare"
    ):
        pos = [t for t in pre_sep[2:] if not t.startswith("-")]
        if pos:
            _record_vault_artifact(pos[0])
    return rc_final
