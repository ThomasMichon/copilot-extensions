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
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextvars import ContextVar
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
_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_ENTRY_META_FIELDS = frozenset({"tripped", "enabled", "reason", "set_by", "set_at"})
_CAPTURE_TRANSPORT_STDOUT: ContextVar[bool] = ContextVar(
    "agent_index_capture_transport_stdout", default=False
)


def should_capture_transport_stdout() -> bool:
    """Return True when client-side ``--format`` needs subprocess stdout captured."""
    return _CAPTURE_TRANSPORT_STDOUT.get()


@contextlib.contextmanager
def _capture_transport_stdout() -> Iterator[None]:
    token = _CAPTURE_TRANSPORT_STDOUT.set(True)
    try:
        yield
    finally:
        _CAPTURE_TRANSPORT_STDOUT.reset(token)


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


def _strip_format_for_transport(sub: str, tokens: Sequence[str], out_fmt: str | None) -> list[str]:
    """Strip ``--format`` so older remote/server-venv runtimes receive legacy flags."""
    cleaned: list[str] = []
    idx = 0
    end_opts = len(tokens)
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            end_opts = len(cleaned)
            cleaned.extend(tokens[idx:])
            break
        if tok == "--format":
            idx += 2
            continue
        if tok.startswith("--format="):
            idx += 1
            continue
        if sub == "search" and out_fmt == "table" and tok == "--json":
            idx += 1
            continue
        cleaned.append(tok)
        idx += 1
    if sub == "search" and out_fmt in {"json", "jsonl"} and "--json" not in cleaned[:end_opts]:
        cleaned.insert(end_opts, "--json")
    return cleaned


def _render_formatted_output(raw_out: str, out_fmt: str, rc: int) -> None:
    """Format captured legacy output on the client while preserving error envelopes."""
    text = raw_out.strip()
    if not text:
        return
    try:
        doc: Any = json.loads(text)
    except ValueError:
        print(text)
        return
    is_error_envelope = isinstance(doc, Mapping) and (
        bool(doc.get("error")) or (rc != 0 and "error" in doc)
    )
    if out_fmt == "json":
        print(json.dumps(doc, indent=2, sort_keys=True))
        return
    if out_fmt == "table":
        if is_error_envelope:
            print(f"error: {doc.get('error')}")
            return
        rows: list[object] | None = None
        if isinstance(doc, Mapping) and isinstance(doc.get("hits"), list):
            rows = doc["hits"]
        elif isinstance(doc, Mapping) and isinstance(doc.get("clusters"), list):
            rows = doc["clusters"]
        elif isinstance(doc, list):
            rows = doc
        if rows is not None:
            for item in rows:
                if isinstance(item, Mapping):
                    parts = [f"{k}={v}" for k, v in sorted(item.items())]
                    print("  ".join(parts))
                else:
                    print(item)
            return
        if isinstance(doc, Mapping):
            for k, v in sorted(doc.items()):
                rendered_val = (
                    json.dumps(v, sort_keys=True) if isinstance(v, (Mapping, list)) else str(v)
                )
                print(f"{k}: {rendered_val}")
            return
        print(doc)
        return
    # jsonl (NDJSON): preserve error envelopes before unpacking hits/clusters.
    if is_error_envelope:
        print(json.dumps(doc, sort_keys=True))
        return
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
            tier = _PROC_TIERS[orig_cmd]
            step: dict[str, object] = {"step": f"index-{orig_cmd}"}
            if getattr(parsed_args, "source", None):
                step["source"] = str(parsed_args.source)
            if getattr(parsed_args, "full", False):
                step["full"] = True
            plan = {
                "ok": True,
                "dry_run": True,
                "action": f"agent-index {orig_cmd}",
                "tier": tier,
                "target": str(getattr(parsed_args, "source", None) or "local-index"),
                "reversible": tier != "DESTRUCTIVE",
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
        elif hasattr(parsed_args, "json"):
            parsed_args.json = True
        if out_fmt == "json":
            return int(orig_func(parsed_args))
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = int(orig_func(parsed_args))
        except BaseException:
            captured = buf.getvalue()
            if captured:
                sys.stdout.write(captured)
            raise
        _render_formatted_output(buf.getvalue(), str(out_fmt), rc)
        return rc

    ns.func = _formatted_func
    return ns


def dispatch_converged_main(
    args: argparse.Namespace,
    *,
    raw_argv: list[str],
    transport_mod: Any,
    dispatch_server_venv: Callable[..., int | None],
    emit_error: Callable[[BaseException], int],
) -> int:
    """Apply KillSwitch and ``--format`` gating before SSH/server-venv transport dispatch."""
    sub = getattr(args, "command", None)
    rewritten_raw = list(getattr(args, "_converged_argv", None) or raw_argv)
    if sub is None:
        sub, rewritten_raw = "status", ["status"]

    out_fmt = getattr(args, "out_format", None)
    if out_fmt is not None and not convergence_enabled():
        print("agent-index: --format is disabled by killswitch", file=sys.stderr)
        return 2

    if sub == "status":
        role, _indexer = transport_mod.plan_route()
        if role == "unconfigured":
            return int(args.func(args))

    transport_argv = (
        _strip_format_for_transport(str(sub), rewritten_raw, str(out_fmt))
        if out_fmt is not None
        else rewritten_raw
    )

    def _run_transport(call: Callable[[], int | None]) -> int | None:
        if out_fmt is None:
            return call()
        buf = io.StringIO()
        try:
            with _capture_transport_stdout(), contextlib.redirect_stdout(buf):
                rc = call()
        except BaseException:
            captured = buf.getvalue()
            if captured:
                sys.stdout.write(captured)
            raise
        if rc is None:
            return None
        _render_formatted_output(buf.getvalue(), str(out_fmt), int(rc))
        return int(rc)

    if sub in transport_mod.DELEGABLE:
        rc = _run_transport(lambda: transport_mod.maybe_delegate(sub, transport_argv))
        if rc is not None:
            return rc

    if sub in {"index", "index-worker", "search", "similar", "clusters"}:
        role, _indexer = transport_mod.plan_route()
        if role == "host":
            def _invoke_venv() -> int | None:
                if out_fmt is not None:
                    args._capture_stdout = True
                try:
                    return dispatch_server_venv(args, sub, raw_args=transport_argv)
                finally:
                    if out_fmt is not None:
                        args._capture_stdout = False

            try:
                dispatched = _run_transport(_invoke_venv)
            except (FileNotFoundError, RuntimeError) as exc:
                if out_fmt is None:
                    return emit_error(exc)
                err_buf = io.StringIO()
                try:
                    with contextlib.redirect_stdout(err_buf):
                        err_rc = emit_error(exc)
                except BaseException:
                    captured = err_buf.getvalue()
                    if captured:
                        sys.stdout.write(captured)
                    raise
                _render_formatted_output(err_buf.getvalue(), str(out_fmt), int(err_rc))
                return int(err_rc)
            if dispatched is not None:
                return dispatched

    return int(args.func(args))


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
            parsed._converged_argv = rewritten
        else:
            rewritten_list = _rewrite_tokens(list(args))
            parsed = orig_parse_args(rewritten_list, namespace)
            parsed._converged_argv = rewritten_list
        return _wrap_parsed_namespace(parsed)

    parser.__dict__["parse_args"] = _converged_parse_args
