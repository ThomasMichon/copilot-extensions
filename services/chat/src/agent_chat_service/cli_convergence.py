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
from .store import strict_json, validate_request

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
        if raw.get("tripped") is False or raw.get("enabled") is True:
            return False
        return True
    return False


def _yaml_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    if val.startswith("{") and val.endswith("}"):
        out: dict[str, object] = {}
        inner = val[1:-1].strip()
        if inner:
            for pair in inner.split(","):
                if ":" in pair:
                    ik, iv = pair.split(":", 1)
                    out[ik.strip().strip("\"'")] = _yaml_scalar(iv)
        return out
    lowered = val.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    return val


def _table_tripped(data: Mapping[object, object], target: str, *, is_guid: bool) -> bool:
    section_key = "tripped_guids" if is_guid else "subsystems"
    section = data.get(section_key)
    if isinstance(section, list):
        items = {str(x).strip().lower() for x in section if isinstance(x, str)}
        return target in items
    if isinstance(section, Mapping):
        for raw_k, raw_v in section.items():
            if isinstance(raw_k, str) and raw_k.strip().lower() == target:
                return _entry_meta_tripped(raw_v, is_subsystem=not is_guid)
    if target in data:
        return _entry_meta_tripped(data[target], is_subsystem=not is_guid)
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
        "steps": [step],
        "warnings": [],
    }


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
            vals.append(json.dumps(raw_v) if isinstance(raw_v, (dict, list)) else str(raw_v or ""))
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
        parsed = strict_json(text.encode("utf-8"))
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
) -> None:
    """Record a posted chat message under ``$CE_JOB_ID`` when ``agent-cli-core`` is present."""
    if not convergence_enabled():
        return
    event = result.get("event")
    event_id = event.get("id") if isinstance(event, Mapping) else None
    if event_id is None:
        return
    try:
        core = importlib.import_module("agent_cli_core")
        core.record_emergent_artifact(
            "chat_message",
            f"{channel}#{event_id}",
            metadata={"channel": channel, "request_id": req_id},
        )
    except Exception:
        return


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
    list_spec: dict[str, tuple[str, tuple[str, ...]]] = {
        "status": ("pending_posts", ("channel", "request_id")),
        "members": ("members", ("codename", "joined_at")),
        "thread": ("entries", ("thread_root", "attention", "event")),
        "inbox": ("entries", ("thread_root", "attention", "event")),
        "scan": ("events", ("id", "channel", "timestamp")),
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
