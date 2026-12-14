"""Wave 4F2 CLI convergence for ``agent-vault`` (metadata-only, secret-safe)."""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import re
import sqlite3
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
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
    """Return True unless ``agent-vault`` subsystem or Wave 4F2 GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(ks.tripped("agent-vault") or ks.tripped(AGENT_VAULT_CONVERGENCE_GUID))
    except ModuleNotFoundError:
        return not (
            _stdlib_tripped("agent-vault") or _stdlib_tripped(AGENT_VAULT_CONVERGENCE_GUID)
        )


def _default_jobs_db_path() -> Path:
    """Match ``agent_cli_core.default_jobs_db_path`` resolution exactly."""
    override = os.environ.get("CE_JOBS_DB_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    durable = os.environ.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
    else:
        agent_home = os.environ.get("AGENT_HOME", "").strip()
        home = Path(agent_home).expanduser() if agent_home else Path.home()
        base = home / ".copilot-extensions"
    return base / "state" / "jobs.sqlite3"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _record_vault_artifact(entry_path: str) -> None:
    job_id = os.environ.get("CE_JOB_ID", "").strip()
    parent_ref = os.environ.get("CE_PARENT_CLAIM_REF", "").strip()
    if (not job_id and not parent_ref) or not entry_path or not convergence_enabled():
        return
    try:
        core = importlib.import_module("agent_cli_core")
        core.record_emergent_artifact("vault-entry", entry_path, metadata={"entry": entry_path})
        return
    except ModuleNotFoundError:
        pass
    effective_job = job_id or f"claim:{parent_ref}"
    db_path = _default_jobs_db_path()
    with contextlib.suppress(OSError, sqlite3.Error):
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=5.0)) as conn:
            conn.execute("PRAGMA busy_timeout=5000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    command_json TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    idempotency_key TEXT,
                    owner_pid INTEGER,
                    settling INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    pid INTEGER,
                    returncode INTEGER,
                    stdout_path TEXT NOT NULL,
                    stderr_path TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_idempotency_key "
                "ON jobs(idempotency_key) WHERE idempotency_key IS NOT NULL"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS job_artifacts (
                    artifact_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    parent_claim_ref TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    ref TEXT NOT NULL,
                    metadata_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    UNIQUE(job_id, kind, ref)
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_job_artifacts_job ON job_artifacts(job_id)"
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO job_artifacts (
                    job_id, parent_claim_ref, kind, ref, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    effective_job,
                    parent_ref,
                    "vault-entry",
                    entry_path.strip(),
                    json.dumps({"entry": entry_path.strip()}, sort_keys=True, ensure_ascii=False),
                    _utc_now_iso(),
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


def _build_vault_validation_parser(*, include_dry_run: bool = False) -> argparse.ArgumentParser:
    """Build a non-executing parser matching ``agent-vault`` mutating/artifact subcommands."""
    parser = argparse.ArgumentParser(prog="agent-vault")
    sub = parser.add_subparsers(dest="command")

    p_add = sub.add_parser("add", help="Create a new vault entry")
    p_add.add_argument("entry", help="Entry path")
    p_add.add_argument("-u", "--username", help="Username")
    p_add.add_argument("--url", help="URL")
    p_add.add_argument("--password", help="Password (prompted if not given and -g not set)")
    p_add.add_argument("-g", "--generate", action="store_true", help="Generate a random password")

    p_rm = sub.add_parser("remove", aliases=["rm"], help="Remove an entry")
    p_rm.add_argument("entry", help="Entry path")
    p_rm.add_argument("-f", "--force", action="store_true")

    p_mv = sub.add_parser("move", aliases=["mv"], help="Move an entry to another group")
    p_mv.add_argument("entry", help="Entry path")
    p_mv.add_argument("dest", help="Destination group")
    p_mv.add_argument("-f", "--force", action="store_true")

    sub.add_parser("lock", help="Lock vault and keep service running")
    sub.add_parser("stop", help="Stop the vault service")
    sub.add_parser("cache-clear", help="Wipe the persistent on-disk credential cache")

    p_pop = sub.add_parser("cache-populate", help="Pre-warm the cache for a set of entries")
    p_pop.add_argument("--entry", action="append", metavar="PATH[:FIELD]")
    p_pop.add_argument("--manifest")
    p_pop.add_argument("--machine")
    p_pop.add_argument("--prompt", action="store_true")
    p_pop.add_argument("--verify", action="store_true")

    p_ssh = sub.add_parser("ssh-key", help="Prepare a create-only Vault-backed SSH key")
    ssh_sub = p_ssh.add_subparsers(dest="ssh_key_command", required=True)
    p_prep = ssh_sub.add_parser("prepare", help="Reuse a validated SSH pair")
    p_prep.add_argument("--entry", required=True)
    p_prep.add_argument("--initialize", action="store_true")
    p_prep.add_argument("--confirm-initialization", action="store_true")
    p_prep.add_argument("--prompt", action="store_true")
    p_prep.add_argument("--require-running", action="store_true")
    p_prep.add_argument("--json", action="store_true")

    if include_dry_run:
        for verb in _PROC_TIERS:
            sp = sub.choices.get(verb)
            if sp is not None and "--dry-run" not in sp._option_string_actions:
                sp.add_argument(
                    "--dry-run",
                    action="store_true",
                    default=False,
                    help="[PROC] preview mutation plan as JSON without side effects",
                )
    return parser


def _parse_vault_args(tokens: list[str], *, include_dry_run: bool = False) -> argparse.Namespace:
    """Parse ``agent-vault`` argv without executing handlers or exposing secret values."""
    parser = _build_vault_validation_parser(include_dry_run=include_dry_run)
    return parser.parse_args(tokens)


def _extract_safe_entry(parsed: argparse.Namespace) -> str | None:
    """Extract only the non-secret entry identifier from a parsed namespace."""
    raw_entry = getattr(parsed, "entry", None)
    if isinstance(raw_entry, str) and raw_entry.strip():
        return raw_entry.strip()
    if isinstance(raw_entry, list):
        entries = [
            str(item).strip()
            for item in raw_entry
            if isinstance(item, str) and item.strip()
        ]
        if entries:
            return ", ".join(entries)
    return None


def _parse_artifact_entry(tokens: list[str]) -> str | None:
    """Parse only the validated non-secret entry path for post-success artifact capture."""
    sink_out = io.StringIO()
    sink_err = io.StringIO()
    try:
        with contextlib.redirect_stdout(sink_out), contextlib.redirect_stderr(sink_err):
            parsed = _parse_vault_args(tokens, include_dry_run=False)
    except SystemExit:
        return None
    raw_entry = getattr(parsed, "entry", None)
    return raw_entry.strip() if isinstance(raw_entry, str) and raw_entry.strip() else None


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
        parsed_dry = _parse_vault_args(tokens, include_dry_run=True)
        if bool(getattr(parsed_dry, "dry_run", False)):
            if not convergence_enabled():
                print(
                    f"agent-vault {verb}: --dry-run is disabled by killswitch",
                    file=sys.stderr,
                )
                return 2
            target_entry = _extract_safe_entry(parsed_dry) or verb
            tier = _PROC_TIERS[verb]
            plan = {
                "ok": True,
                "dry_run": True,
                "action": f"agent-vault {verb}",
                "tier": tier,
                "target": target_entry,
                "reversible": tier != "DESTRUCTIVE",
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
            stripped_pre = stripped[: stripped.index("--")] if "--" in stripped else stripped
            if {"-h", "--help"} & set(stripped_pre):
                return command(stripped)
            if not convergence_enabled():
                print("agent-vault: --format is disabled by killswitch", file=sys.stderr)
                return 2
            sep_idx = stripped.index("--") if "--" in stripped else len(stripped)
            opts_part = stripped[:sep_idx]
            tail_part = stripped[sep_idx:]
            if out_fmt == "table":
                no_json = [t for t in opts_part if t != "--json"] + tail_part
                return command(no_json)
            with_json = (
                stripped if "--json" in opts_part else [*opts_part, "--json", *tail_part]
            )
            if out_fmt == "json":
                return command(with_json)
            buf = io.StringIO()
            try:
                with contextlib.redirect_stdout(buf):
                    rc = command(with_json)
            except BaseException:
                captured = buf.getvalue()
                if captured:
                    sys.stdout.write(captured)
                raise
            raw_out = buf.getvalue().strip()
            if raw_out:
                try:
                    parsed: Any = json.loads(raw_out)
                    is_error_envelope = isinstance(parsed, Mapping) and (
                        bool(parsed.get("error")) or (rc not in (0, None) and "error" in parsed)
                    )
                    if is_error_envelope:
                        print(json.dumps(parsed, sort_keys=True))
                    elif isinstance(parsed, list):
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
                    elif isinstance(parsed, Mapping) and isinstance(parsed.get("results"), list):
                        for row in parsed["results"]:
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
    is_artifact_op = verb == "add" or (
        len(tokens) >= 2 and tokens[0] == "ssh-key" and tokens[1] == "prepare"
    )
    if (
        rc_final in (0, None)
        and is_artifact_op
        and (
            os.environ.get("CE_JOB_ID", "").strip()
            or os.environ.get("CE_PARENT_CLAIM_REF", "").strip()
        )
    ):
        entry_path = _parse_artifact_entry(tokens)
        if entry_path:
            _record_vault_artifact(entry_path)
    return rc_final
