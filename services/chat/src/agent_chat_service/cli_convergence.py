"""Wave 4E CLI convergence for ``agent-chat`` with zero-dependency standalone fallback."""

from __future__ import annotations

import argparse
import importlib
import json
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .client import ClientError, TextOutput
from .store import MAX_PAGE_BYTES, strict_json, validate_request

AGENT_CHAT_CONVERGENCE_GUID = "7f2a6d83-4b19-4e52-8c71-9a3f5e2b0d64"

MIGRATION_MAP: dict[str, str] = {
    "send": "post",
    "messages": "read",
    "list-members": "members",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("channel", "join"): "join",
    ("channel", "leave"): "leave",
    ("channel", "members"): "members",
    ("channel", "read"): "read",
    ("channel", "wait"): "wait",
    ("channel", "inbox"): "inbox",
    ("channel", "thread"): "thread",
    ("message", "post"): "post",
    ("message", "read"): "read",
    ("message", "thread"): "thread",
    ("message", "collaborate"): "collaborate",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "read <channel> --format jsonl",
    "members <channel> --format jsonl",
    "inbox <channel> --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "join <channel> [--dry-run]",
    "post <channel> <text> --key <id> [--dry-run]",
    "leave <channel> [--dry-run]",
)

_GLOBAL_VALUE_FLAGS: frozenset[str] = frozenset({"--config"})
_DRY_RUN_COMMANDS: frozenset[str] = frozenset({"join", "leave", "post", "collaborate"})
_GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ALL_TOKENS = frozenset({"*", "all"})
_ENTRY_META_FIELDS = frozenset({"tripped", "enabled", "reason", "set_by", "set_at"})
_TABLE_CONTRACT_ID = "copilot-extensions.killswitch-table"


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


def _parse_yaml_value(raw_val: str) -> object:
    flow = _parse_inline_flow(raw_val)
    return flow if flow is not None else _parse_yaml_scalar(raw_val)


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


def _parse_minimal_yaml(text: str) -> dict[str, object]:
    """Dependency-free indentation-stack YAML subset parser matching ``agent_killswitch``."""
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


def _parse_raw_table(data: object) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    if not isinstance(data, dict):
        raise ValueError("killswitch table must be a mapping")
    if "contract" in data:
        contract = data["contract"]
        if (
            not isinstance(contract, dict)
            or contract.get("id") != _TABLE_CONTRACT_ID
            or contract.get("version") != 1
        ):
            raise ValueError("unsupported killswitch-table contract")

    guids: dict[str, dict[str, str]] = {}
    raw_guids = data.get("tripped_guids", {})
    if isinstance(raw_guids, list):
        for item in raw_guids:
            if isinstance(item, str) and _GUID_RE.match(item.strip()) is not None:
                guids[item.strip().lower()] = {}
    elif isinstance(raw_guids, dict):
        for k, v in raw_guids.items():
            if isinstance(k, str) and _GUID_RE.match(k.strip()) is not None:
                meta = _parse_entry_meta(v)
                if meta is not None:
                    guids[k.strip().lower()] = meta
    elif raw_guids is not None:
        raise ValueError("tripped_guids must be an object or array")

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
    elif raw_subs is not None:
        raise ValueError("subsystems must be an object or array")

    return guids, subsystems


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


def _stdlib_tripped(key: str) -> bool:
    target = key.strip().lower()
    is_guid = _GUID_RE.match(target) is not None
    raw_env = os.environ.get("CE_KILLSWITCH", "").strip()
    if raw_env:
        tokens = frozenset(p.strip().lower() for p in re.split(r"[,;\s]+", raw_env) if p.strip())
        if (tokens & _ALL_TOKENS) or _matches_subsystem_hierarchy(target, tokens):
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
        stripped = text.lstrip()
        if stripped.startswith("{") or stripped.startswith("["):
            loaded: object = json.loads(text)
        else:
            if ":" not in text and text.strip():
                return False
            loaded = _parse_minimal_yaml(text)
        guids, subsystems = _parse_raw_table(loaded)
    except (OSError, UnicodeError, ValueError):
        return False
    if is_guid:
        return target in guids
    return _matches_subsystem_hierarchy(target, subsystems)


def convergence_enabled() -> bool:
    """Return True unless ``agent-chat`` subsystem or Wave 4E GUID is tripped."""
    try:
        ks = importlib.import_module("agent_killswitch")
        return not bool(ks.tripped("agent-chat") or ks.tripped(AGENT_CHAT_CONVERGENCE_GUID))
    except ModuleNotFoundError:
        return not (_stdlib_tripped("agent-chat") or _stdlib_tripped(AGENT_CHAT_CONVERGENCE_GUID))


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            return n
        if tok in _GLOBAL_VALUE_FLAGS:
            if idx + 1 >= n:
                return n
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return n


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    """Rewrite ``MIGRATION_MAP`` aliases (with ``[CLI-RELEARN]``) and noun-verb forms."""
    if argv is None:
        raw = list(sys.argv[1:])
        rewritten = _rewrite_tokens(raw)
        if rewritten != raw:
            sys.argv[1:] = rewritten
        return None
    return _rewrite_tokens(list(argv))


def _emit_relearn_card(verb: str, canonical: str) -> None:
    try:
        core = importlib.import_module("agent_cli_core")
        card, _ = core.format_relearn_card(
            "agent-chat",
            verb,
            known_verbs=("join", "leave", "post", "read", "wait", "members", "thread", "inbox"),
            migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
            data_examples=DATA_EXAMPLES,
            proc_examples=PROC_EXAMPLES,
        )
        print(card, file=sys.stderr)
    except ModuleNotFoundError:
        print(
            f"[CLI-RELEARN] `agent-chat {verb}` moved to `agent-chat {canonical}`.",
            file=sys.stderr,
        )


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
    _emit_relearn_card(first, canonical)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def augment_chat_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Attach ``--format``, ``--dry-run``, and ``--key`` across ``agent-chat`` subcommands."""
    for data_verb in ("status", "read", "members", "thread", "inbox", "scan", "resolve"):
        p = sub.choices.get(data_verb)
        if p is not None:
            p.add_argument(
                "--format",
                dest="out_format",
                choices=("table", "json", "jsonl"),
                default=None,
                help="[DATA] output format: json (default), jsonl (NDJSON), or table",
            )
    for proc_verb in ("join", "leave", "post", "collaborate"):
        p = sub.choices.get(proc_verb)
        if p is not None:
            p.add_argument(
                "--dry-run",
                action="store_true",
                default=False,
                help="[PROC] validate inputs and preview mutation plan without network writes",
            )
    for keyed_verb in ("post", "collaborate"):
        p = sub.choices.get(keyed_verb)
        if p is not None:
            for action in p._actions:
                if "--request-id" in action.option_strings:
                    action.required = False
            p.add_argument(
                "--key",
                dest="idem_key",
                default=None,
                help="[PROC] scoped idempotency key (alias for --request-id)",
            )


def resolve_effective_request_id(args: argparse.Namespace) -> str:
    """Resolve and cross-validate ``--request-id`` and ``--key``."""
    req_id = getattr(args, "request_id", None)
    idem_key = getattr(args, "idem_key", None)
    if idem_key is not None and not convergence_enabled():
        raise ClientError("killswitch_tripped", "--key is disabled by killswitch.")
    if req_id is not None and idem_key is not None and str(req_id) != str(idem_key):
        raise ClientError(
            "invalid_request",
            "--key and --request-id cannot specify different request identifiers.",
        )
    chosen = idem_key if idem_key is not None else req_id
    if not isinstance(chosen, str) or not chosen.strip():
        raise ClientError("invalid_request", "Provide --request-id or --key.")
    return chosen


def maybe_handle_chat_dry_run(
    args: argparse.Namespace,
    configured_fn: Callable[[str | None], Any],
    *,
    max_body_bytes: int,
) -> dict[str, Any] | None:
    """Validate inputs and return a structured ``DryRunPlan`` dict when ``--dry-run`` is set."""
    if not bool(getattr(args, "dry_run", False)):
        return None
    cmd = str(getattr(args, "command", "") or "")
    if cmd not in _DRY_RUN_COMMANDS:
        return None
    if not convergence_enabled():
        raise ClientError("killswitch_tripped", f"--dry-run on {cmd} is disabled by killswitch.")
    client = configured_fn(getattr(args, "config", None))
    channel = str(getattr(args, "channel", "") or "")
    step: dict[str, object] = {"step": f"chat-{cmd}", "channel": channel}
    if cmd == "join":
        validate_request({"op": "join", "channel": channel, "actor": client.actor})
    elif cmd == "leave":
        validate_request({"op": "leave", "channel": channel, "codename": client.actor["codename"]})
    elif cmd == "post":
        req_id = resolve_effective_request_id(args)
        text = args.text
        if text == "-":
            text = sys.stdin.buffer.read(8193).decode("utf-8")
        validate_request(
            {
                "op": "post",
                "channel": channel,
                "codename": client.actor["codename"],
                "text": text,
                "request_id": req_id,
            }
        )
        step["key"] = req_id
        step["text_chars"] = len(text)
    else:
        from .collaboration import normalize

        req_id = resolve_effective_request_id(args)
        fields = strict_json(sys.stdin.buffer.read(max_body_bytes + 1))
        if not isinstance(fields, dict) or set(fields) != {"text", "collaboration"}:
            raise ClientError("invalid_request", "Provide exactly text and collaboration.")
        validate_request(
            {
                "op": "post",
                "channel": channel,
                "codename": client.actor["codename"],
                "text": fields["text"],
                "request_id": req_id,
                "collaboration": normalize(fields["collaboration"]),
            }
        )
        step["key"] = req_id
    return {
        "dry_run": True,
        "action": f"agent-chat {cmd}",
        "tier": "MUTATE",
        "target": channel,
        "reversible": cmd not in {"post", "collaborate"},
        "steps": [step],
        "warnings": [],
    }


_TABLE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _sanitize_table_cell(text: str) -> str:
    """Escape C0/DEL/C1 terminal control characters for ``--format table`` cells."""
    return _TABLE_CONTROL_RE.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


def _render_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    raw_fmt: str,
    columns: Sequence[str],
    stream: TextOutput,
    include_header: bool = True,
) -> None:
    if raw_fmt == "jsonl":
        lines = "".join(json.dumps(dict(r), sort_keys=True) + "\n" for r in rows)
        if lines and stream.write(lines) != len(lines):
            raise ClientError(
                "output_incomplete", "Output was incomplete; progress was not committed."
            )
        stream.flush()
        return
    if not rows:
        return
    body_lines: list[str] = ["  ".join(c.upper() for c in columns)] if include_header else []
    for r in rows:
        vals: list[str] = []
        for col in columns:
            raw_v = r.get(col)
            if raw_v is None:
                vals.append("")
            elif isinstance(raw_v, (dict, list)):
                vals.append(_sanitize_table_cell(json.dumps(raw_v, sort_keys=True)))
            else:
                vals.append(_sanitize_table_cell(str(raw_v)))
        body_lines.append("  ".join(vals))
    rendered = "\n".join(body_lines) + "\n"
    if stream.write(rendered) != len(rendered):
        raise ClientError(
            "output_incomplete", "Output was incomplete; progress was not committed."
        )
    stream.flush()


class FormattedReadStream:
    """Adapter preserving ``Client.read``'s flush-before-cursor-commit invariant."""

    def __init__(self, underlying: TextOutput, *, raw_fmt: str) -> None:
        self._underlying = underlying
        self._raw_fmt = raw_fmt
        self._header_emitted = False

    def write(self, text: str) -> int:
        parsed = strict_json(text.encode("utf-8"), max_bytes=MAX_PAGE_BYTES)
        if not isinstance(parsed, Mapping):
            raise ClientError("invalid_response", "Invalid read page.")
        raw_msgs = parsed.get("messages")
        rows: list[Mapping[str, object]] = []
        if isinstance(raw_msgs, list):
            for msg in raw_msgs:
                if isinstance(msg, Mapping):
                    author = msg.get("author")
                    codename = author.get("codename") if isinstance(author, Mapping) else None
                    rows.append({**dict(msg), "codename": codename})
        _render_rows(
            rows,
            raw_fmt=self._raw_fmt,
            columns=("id", "channel", "codename", "timestamp", "text"),
            stream=self._underlying,
            include_header=not self._header_emitted,
        )
        if rows and self._raw_fmt == "table":
            self._header_emitted = True
        return len(text)

    def flush(self) -> None:
        self._underlying.flush()


def maybe_record_chat_artifact(
    channel: str,
    req_id: str,
    result: Mapping[str, Any],
    *,
    transport_identity: str = "",
) -> None:
    """Record a posted chat message under ``$CE_JOB_ID`` when ``agent-cli-core`` is present."""
    if not convergence_enabled():
        return
    event = result.get("event")
    event_id = event.get("id") if isinstance(event, Mapping) else None
    if event_id is None:
        return
    identity = transport_identity.strip()
    ref = f"{identity}#{channel}#{event_id}" if identity else f"{channel}#{event_id}"
    metadata: dict[str, object] = {
        "channel": channel,
        "event_id": event_id,
        "request_id": req_id,
    }
    if identity:
        metadata["transport_identity"] = identity
    try:
        core = importlib.import_module("agent_cli_core")
        core.record_emergent_artifact(
            "chat_message",
            ref,
            metadata=metadata,
        )
    except Exception:
        return


def _emit_view_formatted(
    cmd: str,
    result: Mapping[str, Any],
    *,
    raw_fmt: str,
    stream: TextOutput,
) -> None:
    primary_label = "actionable" if cmd == "inbox" else "entries"
    collections: tuple[tuple[str, str], ...] = (
        (("entries", primary_label), ("recent", "recent"))
        if cmd == "inbox"
        else (("entries", primary_label),)
    )
    jsonl_records: list[dict[str, object]] = []
    table_rows: list[dict[str, object]] = []
    for field, label in collections:
        raw_items = result.get(field)
        if not isinstance(raw_items, list):
            continue
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            jsonl_records.append({"record_type": "message", "collection": label, **dict(item)})
            ev = item.get("event")
            ev_map = ev if isinstance(ev, Mapping) else {}
            author = ev_map.get("author")
            codename = author.get("codename") if isinstance(author, Mapping) else None
            table_rows.append(
                {
                    "collection": label,
                    "id": ev_map.get("id"),
                    "thread_root": item.get("thread_root"),
                    "attention": item.get("attention"),
                    "codename": codename,
                    "text": ev_map.get("text"),
                }
            )
    page_rec: dict[str, object] = {
        "record_type": "page",
        "view": result.get("view", cmd),
        "channel": result.get("channel"),
        "codename": result.get("codename"),
        "epoch": result.get("epoch"),
        "head": result.get("head"),
        "count": result.get("count"),
        "more": result.get("more"),
        "next": result.get("next"),
    }
    if cmd == "thread" and "thread_root" in result:
        page_rec["thread_root"] = result.get("thread_root")
    if raw_fmt == "jsonl":
        jsonl_records.append(page_rec)
        _render_rows(jsonl_records, raw_fmt="jsonl", columns=(), stream=stream)
        return
    if table_rows:
        _render_rows(
            table_rows,
            raw_fmt="table",
            columns=("collection", "id", "thread_root", "attention", "codename", "text"),
            stream=stream,
        )
    page_cols: tuple[str, ...] = (
        ("record_type", "view", "epoch", "head", "thread_root", "count", "more", "next")
        if cmd == "thread"
        else ("record_type", "view", "epoch", "head", "count", "more", "next")
    )
    _render_rows([page_rec], raw_fmt="table", columns=page_cols, stream=stream)


def _emit_scan_formatted(
    result: Mapping[str, Any],
    *,
    raw_fmt: str,
    stream: TextOutput,
) -> None:
    raw_events = result.get("events")
    jsonl_records: list[dict[str, object]] = []
    table_rows: list[dict[str, object]] = []
    if isinstance(raw_events, list):
        for ev in raw_events:
            if not isinstance(ev, Mapping):
                continue
            jsonl_records.append({"record_type": "message", **dict(ev)})
            author = ev.get("author")
            codename = author.get("codename") if isinstance(author, Mapping) else None
            table_rows.append(
                {
                    "id": ev.get("id"),
                    "channel": ev.get("channel"),
                    "codename": codename,
                    "timestamp": ev.get("timestamp"),
                }
            )
    page_rec: dict[str, object] = {
        "record_type": "page",
        "schema": result.get("schema"),
        "installation_id": result.get("installation_id"),
        "codename": result.get("codename"),
        "epoch": result.get("epoch"),
        "channels": result.get("channels"),
        "more": result.get("more"),
    }
    if raw_fmt == "jsonl":
        jsonl_records.append(page_rec)
        _render_rows(jsonl_records, raw_fmt="jsonl", columns=(), stream=stream)
        return
    if table_rows:
        _render_rows(
            table_rows,
            raw_fmt="table",
            columns=("id", "channel", "codename", "timestamp"),
            stream=stream,
        )
    _render_rows(
        [page_rec],
        raw_fmt="table",
        columns=("record_type", "epoch", "more", "channels"),
        stream=stream,
    )


def _emit_members_formatted(
    result: Mapping[str, Any],
    *,
    raw_fmt: str,
    stream: TextOutput,
) -> None:
    raw_members = result.get("members")
    member_rows = [
        dict(item)
        for item in (raw_members if isinstance(raw_members, list) else [])
        if isinstance(item, Mapping)
    ]
    page_rec: dict[str, object] = {
        "record_type": "page",
        "channel": result.get("channel"),
        "count": len(member_rows),
        "more": bool(result.get("more", False)),
        "next_after": result.get("next_after"),
    }
    if raw_fmt == "jsonl":
        records: list[dict[str, object]] = [
            {"record_type": "member", **row} for row in member_rows
        ]
        records.append(page_rec)
        _render_rows(records, raw_fmt="jsonl", columns=(), stream=stream)
        return
    if member_rows:
        _render_rows(
            member_rows,
            raw_fmt="table",
            columns=("codename", "joined_at"),
            stream=stream,
        )
    _render_rows(
        [page_rec],
        raw_fmt="table",
        columns=("record_type", "channel", "count", "more", "next_after"),
        stream=stream,
    )


def emit_chat_formatted(
    cmd: str,
    result: dict[str, Any],
    *,
    raw_fmt: str | None,
    default_emit: Callable[[dict[str, Any], TextOutput], None],
    stream: TextOutput,
) -> None:
    """Format non-streaming ``agent-chat`` read responses when ``--format`` is supplied."""
    if raw_fmt is None:
        default_emit(result, stream)
        return
    if not convergence_enabled():
        raise ClientError("killswitch_tripped", "--format is disabled by killswitch.")
    if raw_fmt == "json":
        default_emit(result, stream)
        return
    if cmd in ("thread", "inbox"):
        _emit_view_formatted(cmd, result, raw_fmt=raw_fmt, stream=stream)
        return
    if cmd == "scan":
        _emit_scan_formatted(result, raw_fmt=raw_fmt, stream=stream)
        return
    if cmd == "members":
        _emit_members_formatted(result, raw_fmt=raw_fmt, stream=stream)
        return
    list_spec: dict[str, tuple[str, tuple[str, ...]]] = {
        "status": ("pending_posts", ("channel", "request_id")),
    }
    if cmd in list_spec:
        field, cols = list_spec[cmd]
        raw_items = result.get(field)
        rows = [
            item
            for item in (raw_items if isinstance(raw_items, list) else [])
            if isinstance(item, Mapping)
        ]
        _render_rows(rows, raw_fmt=raw_fmt, columns=cols, stream=stream)
        return
    _render_rows([result], raw_fmt=raw_fmt, columns=tuple(sorted(result)), stream=stream)
