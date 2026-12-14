"""Wave 4F1 CLI convergence for ``agent-codespaces`` onto ``agent-cli-core``."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat

AGENT_CODESPACES_CONVERGENCE_GUID = "9a4c7e18-3b52-4d81-8f26-6e1a0c9d3b74"

MIGRATION_MAP: dict[str, str] = {
    "ls": "list",
    "rm": "delete",
    "destroy": "delete",
    "list-leases": "leases",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("space", "list"): "list",
    ("space", "pool"): "pool",
    ("space", "create"): "create",
    ("space", "delete"): "delete",
    ("space", "finalize"): "finalize",
    ("space", "borrow"): "borrow",
    ("space", "release"): "release",
    ("space", "wait"): "wait",
    ("lease", "list"): "leases",
    ("lease", "borrow"): "borrow",
    ("lease", "release"): "release",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "space list --format jsonl",
    "space pool --format jsonl",
    "lease list --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "space borrow <effort> <codespace> [--dry-run]",
    "space delete <codespace> [--dry-run] [--force]",
    "space finalize <codespace> [--delete] [--dry-run]",
)

_TOP_VALUE_FLAGS: frozenset[str] = frozenset({"-p", "--project"})
_DATA_COMMANDS: frozenset[str] = frozenset({"list", "pool", "leases", "in-use", "doctor"})
_DRY_RUN_COMMANDS: frozenset[str] = frozenset(
    {"create", "delete", "finalize", "borrow", "release", "start", "stop"}
)


def convergence_enabled() -> bool:
    """Return True unless ``agent-codespaces`` subsystem or Wave 4F1 GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-codespaces") or tripped(AGENT_CODESPACES_CONVERGENCE_GUID))


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            return n
        if tok in _TOP_VALUE_FLAGS:
            return n if idx + 1 >= n else _find_verb_index_from(tokens, idx + 2)
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return n


def _find_verb_index_from(tokens: Sequence[str], start: int) -> int:
    idx = start
    n = len(tokens)
    while idx < n:
        tok = tokens[idx]
        if tok == "--":
            return n
        if tok in _TOP_VALUE_FLAGS:
            if idx + 1 >= n:
                return n
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        return idx
    return n


def rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    idx = _find_verb_index(tokens)
    if idx >= len(tokens):
        return tokens
    first = tokens[idx]
    if (idx + 1) < len(tokens) and tokens[idx + 1] != "--":
        mapped = _NOUN_VERB_MAP.get((first, tokens[idx + 1]))
        if mapped is not None:
            return [*tokens[:idx], mapped, *tokens[idx + 2 :]]
    canonical = MIGRATION_MAP.get(first)
    if canonical is None:
        return tokens
    from agent_cli_core import format_relearn_card

    card, _ = format_relearn_card(
        "agent-codespaces",
        first,
        known_verbs=(
            "list", "pool", "leases", "create", "borrow", "release", "finalize", "delete",
        ),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def _extract_convergence_flags(
    tokens: list[str], verb_idx: int
) -> tuple[list[str], str | None, bool, str | None]:
    """Extract ``--format`` and ``--dry-run`` before ``--`` on converged subcommands."""
    verb = tokens[verb_idx]
    cleaned: list[str] = list(tokens[: verb_idx + 1])
    raw_fmt: str | None = None
    dry_run = False
    i = verb_idx + 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            cleaned.extend(tokens[i:])
            break
        if verb in _DATA_COMMANDS and (tok == "--format" or tok.startswith("--format=")):
            if tok == "--format":
                if i + 1 >= n:
                    return tokens, None, False, "--format requires table, json, or jsonl"
                val = tokens[i + 1]
                i += 2
            else:
                val = tok.split("=", 1)[1]
                i += 1
            if val not in ("table", "json", "jsonl"):
                return tokens, None, False, f"invalid --format {val!r} (expected table|json|jsonl)"
            raw_fmt = val
            continue
        if verb in _DRY_RUN_COMMANDS and tok == "--dry-run":
            dry_run = True
            i += 1
            continue
        cleaned.append(tok)
        i += 1
    return cleaned, raw_fmt, dry_run, None


def _positional_args_after_verb(tokens: Sequence[str], verb_idx: int) -> list[str]:
    pos: list[str] = []
    i = verb_idx + 1
    n = len(tokens)
    valued = {"--repo", "-r", "--branch", "-b", "--machine", "-m", "--timeout", "--owner"}
    while i < n:
        tok = tokens[i]
        if tok == "--":
            pos.extend(tokens[i + 1 :])
            break
        if tok in valued:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        pos.append(tok)
        i += 1
    return pos


def _handle_dry_run(verb: str, cleaned: list[str], verb_idx: int) -> int:
    if not convergence_enabled():
        print(
            f"[FAIL] agent-codespaces {verb}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        return 2
    pos = _positional_args_after_verb(cleaned, verb_idx)
    if verb in ("delete", "finalize", "release", "start", "stop") and not pos:
        print(f"[FAIL] agent-codespaces {verb}: target name is required", file=sys.stderr)
        return 2
    if verb == "borrow" and len(pos) < 2:
        print(
            "[FAIL] agent-codespaces borrow: <effort> and <codespace> are required",
            file=sys.stderr,
        )
        return 2
    from agent_cli_core import DryRunPlan, Tier

    is_destructive = verb == "delete" or (verb == "finalize" and "--delete" in cleaned)
    tier = Tier.DESTRUCTIVE if is_destructive else Tier.MUTATE
    target = pos[1] if verb == "borrow" else (pos[0] if pos else "codespace")
    step: dict[str, object] = {"step": f"codespace-{verb}", "target": target}
    if verb == "borrow":
        step["effort"] = pos[0]
    if "--force" in cleaned:
        step["force"] = True
    plan = DryRunPlan(
        action=f"agent-codespaces {verb}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def _emit_formatted(verb: str, raw_text: str, raw_fmt: str) -> None:
    parsed = json.loads(raw_text)
    if raw_fmt == "json":
        print(json.dumps(parsed, indent=2, sort_keys=True))
        return
    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    cols_by_verb: dict[str, tuple[str, ...]] = {
        "list": ("name", "repository", "branch", "state", "eligibility"),
        "pool": ("name", "repository", "disposition", "state", "cores"),
        "leases": ("codespace", "effort", "owner"),
        "in-use": ("codespace", "in_use"),
    }
    rows: list[Mapping[str, object]]
    if isinstance(parsed, list):
        rows = [item for item in parsed if isinstance(item, Mapping)]
    elif isinstance(parsed, Mapping):
        if verb == "pool" and isinstance(parsed.get("members"), list):
            rows = [item for item in parsed["members"] if isinstance(item, Mapping)]
        elif verb == "leases" and isinstance(parsed.get("leases"), list):
            rows = [item for item in parsed["leases"] if isinstance(item, Mapping)]
        else:
            rows = [dict(parsed)]
    else:
        rows = [{"value": parsed}]
    emit_records(rows, fmt=fmt, columns=cols_by_verb.get(verb))


def _record_codespace_artifact(verb: str, captured_out: str) -> None:
    if not convergence_enabled():
        return
    lines = [ln.strip() for ln in captured_out.splitlines() if ln.strip()]
    if not lines:
        return
    last = lines[-1]
    cs_name = last
    if last.startswith("{"):
        with contextlib.suppress(ValueError):
            obj = json.loads(last)
            if isinstance(obj, Mapping) and isinstance(obj.get("name"), str):
                cs_name = obj["name"]
    if not cs_name or " " in cs_name:
        return
    with contextlib.suppress(Exception):
        from agent_cli_core import record_emergent_artifact

        record_emergent_artifact("codespace", cs_name, metadata={"verb": verb})


def invoke_converged_main(
    orig_main: Callable[..., Any], *args: Any, **kwargs: Any
) -> Any:
    raw_argv: Sequence[str] | None = args[0] if args else kwargs.get("argv")
    using_sys_argv = raw_argv is None
    tokens = list(sys.argv[1:] if raw_argv is None else raw_argv)
    tokens = rewrite_tokens(tokens)
    verb_idx = _find_verb_index(tokens)
    if verb_idx >= len(tokens):
        return _call_orig(orig_main, tokens if not using_sys_argv else None, args, kwargs)

    cleaned, raw_fmt, dry_run, flag_err = _extract_convergence_flags(tokens, verb_idx)
    if flag_err is not None:
        print(f"[FAIL] agent-codespaces: {flag_err}", file=sys.stderr)
        return 2
    verb = cleaned[verb_idx]
    if dry_run:
        return _handle_dry_run(verb, cleaned, verb_idx)
    if raw_fmt is not None:
        if not convergence_enabled():
            print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
            return 2
        if "--json" not in cleaned[verb_idx + 1 :]:
            cleaned = [*cleaned[: verb_idx + 1], "--json", *cleaned[verb_idx + 1 :]]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        out_text = buf.getvalue().strip()
        if out_text:
            try:
                _emit_formatted(verb, out_text, raw_fmt)
            except ValueError:
                sys.stdout.write(buf.getvalue())
        return rc

    if verb in ("create", "borrow") and convergence_enabled():
        cap_buf = io.StringIO()
        with contextlib.redirect_stdout(cap_buf):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        rendered = cap_buf.getvalue()
        sys.stdout.write(rendered)
        if rc in (0, None):
            _record_codespace_artifact(verb, rendered)
        return rc

    if using_sys_argv and cleaned != sys.argv[1:]:
        sys.argv[1:] = cleaned
        return orig_main(*args, **kwargs)
    return _call_orig(orig_main, cleaned if not using_sys_argv else None, args, kwargs)


def _call_orig(
    orig_main: Callable[..., Any],
    effective_argv: list[str] | None,
    args: tuple[Any, ...],
    kwargs: Mapping[str, Any],
) -> Any:
    if effective_argv is None:
        return orig_main(*args, **kwargs)
    if args:
        return orig_main(effective_argv, *args[1:], **kwargs)
    return orig_main(effective_argv, **{k: v for k, v in kwargs.items() if k != "argv"})
