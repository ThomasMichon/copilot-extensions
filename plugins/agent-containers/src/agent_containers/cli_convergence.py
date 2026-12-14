"""Wave 4F1 CLI convergence for ``agent-containers`` onto ``agent-cli-core``."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from agent_cli_core import OutputFormat

AGENT_CONTAINERS_CONVERGENCE_GUID = "2e8b5c41-6d19-4a73-9b04-8f3c1e7a5d29"

MIGRATION_MAP: dict[str, str] = {
    "ls": "fleet",
    "ps": "fleet",
    "destroy": "remove",
    "list-leases": "leases",
}

_NOUN_VERB_MAP: dict[tuple[str, str], str] = {
    ("container", "list"): "fleet",
    ("container", "stop"): "stop",
    ("container", "remove"): "remove",
    ("container", "borrow"): "borrow",
    ("container", "release"): "release",
    ("fleet", "list"): "fleet",
    ("fleet", "up"): "up",
    ("fleet", "down"): "down",
    ("fleet", "start"): "start",
    ("fleet", "rm"): "rm",
    ("lease", "list"): "leases",
    ("lease", "borrow"): "borrow",
    ("lease", "release"): "release",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "fleet list --format jsonl",
    "lease list --format jsonl",
    "drivers --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "fleet up <fleet> [--count <n>] [--dry-run]",
    "container borrow <effort> [--fleet <f>] [--dry-run]",
    "container remove <name> [--dry-run] [--force]",
)

_TOP_VALUE_FLAGS: frozenset[str] = frozenset({"--fleet-repository"})
_DATA_COMMANDS: frozenset[str] = frozenset({"fleet", "leases", "drivers"})
_DRY_RUN_COMMANDS: frozenset[str] = frozenset(
    {"up", "down", "start", "rm", "stop", "remove", "borrow", "release"}
)


def convergence_enabled() -> bool:
    """Return True unless ``agent-containers`` subsystem or Wave 4F1 GUID is tripped."""
    try:
        from agent_killswitch import tripped
    except ModuleNotFoundError:
        return True
    return not (tripped("agent-containers") or tripped(AGENT_CONTAINERS_CONVERGENCE_GUID))


def _find_verb_index(tokens: Sequence[str]) -> int:
    idx = 0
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
        "agent-containers",
        first,
        known_verbs=(
            "fleet", "leases", "drivers", "up", "down", "start", "rm", "borrow", "remove",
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
    valued = {"--count", "--container", "--fleet"}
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
            f"[FAIL] agent-containers {verb}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        return 2
    pos = _positional_args_after_verb(cleaned, verb_idx)
    if not pos:
        print(f"[FAIL] agent-containers {verb}: target argument is required", file=sys.stderr)
        return 2
    from agent_cli_core import DryRunPlan, Tier

    tier = Tier.DESTRUCTIVE if verb in ("rm", "remove") else Tier.MUTATE
    target = pos[0]
    step: dict[str, object] = {"step": f"container-{verb}", "target": target}
    if "--force" in cleaned:
        step["force"] = True
    plan = DryRunPlan(
        action=f"agent-containers {verb}",
        tier=tier,
        target=target,
        steps=(step,),
    )
    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def _emit_formatted_rows(
    rows: Sequence[Mapping[str, object]],
    *,
    raw_fmt: str,
    columns: Sequence[str] | None,
) -> None:
    if raw_fmt == "json":
        print(json.dumps([dict(r) for r in rows], indent=2, sort_keys=True))
        return
    from agent_cli_core import emit_records

    fmt: OutputFormat = "jsonl" if raw_fmt == "jsonl" else "table"
    emit_records(rows, fmt=fmt, columns=columns)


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
        print(f"[FAIL] agent-containers: {flag_err}", file=sys.stderr)
        return 2
    verb = cleaned[verb_idx]
    if dry_run:
        return _handle_dry_run(verb, cleaned, verb_idx)
    if raw_fmt is not None:
        if not convergence_enabled():
            print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
            return 2
        if verb == "leases":
            from .lease import list_leases

            lease_rows: list[dict[str, object]] = [
                {
                    "container": entry.container,
                    "effort": entry.effort,
                    "host": entry.host,
                    "pid": entry.pid,
                }
                for entry in list_leases()
            ]
            _emit_formatted_rows(
                lease_rows,
                raw_fmt=raw_fmt,
                columns=("container", "effort", "host", "pid"),
            )
            return 0
        if "--json" not in cleaned[verb_idx + 1 :]:
            cleaned = [*cleaned[: verb_idx + 1], "--json", *cleaned[verb_idx + 1 :]]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        out_text = buf.getvalue().strip()
        if out_text:
            try:
                parsed = json.loads(out_text)
                if raw_fmt == "json":
                    print(json.dumps(parsed, indent=2, sort_keys=True))
                else:
                    cols = ("name", "fleet", "state", "leased_to") if verb == "fleet" else None
                    items = parsed if isinstance(parsed, list) else [parsed]
                    rows = [x for x in items if isinstance(x, Mapping)]
                    _emit_formatted_rows(rows, raw_fmt=raw_fmt, columns=cols)
            except ValueError:
                sys.stdout.write(buf.getvalue())
        return rc

    if verb == "borrow" and convergence_enabled():
        cap_buf = io.StringIO()
        with contextlib.redirect_stdout(cap_buf):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        rendered = cap_buf.getvalue()
        sys.stdout.write(rendered)
        if rc in (0, None):
            cname = rendered.strip().splitlines()[-1].strip() if rendered.strip() else ""
            if cname and " " not in cname:
                with contextlib.suppress(Exception):
                    from agent_cli_core import record_emergent_artifact

                    record_emergent_artifact("container", cname, metadata={"verb": "borrow"})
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
