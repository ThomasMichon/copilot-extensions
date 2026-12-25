"""Wave 4F1 CLI convergence for ``agent-containers`` onto ``agent-cli-core``."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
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


def _build_validation_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-containers",
        description="Local Docker dev-container fleet + lease broker",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Debug logging")
    parser.add_argument(
        "--fleet-repository", type=Path, default=None,
        help="Checkout supplying fleet configuration",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    up_p = sub.add_parser("up", help="Provision/top-up a fleet")
    up_p.add_argument("fleet", help="Fleet name (from containers.yaml)")
    up_p.add_argument("--count", type=int, default=None, help="Target size")
    up_p.add_argument("--json", action="store_true", help="Emit operation result JSON")
    up_p.add_argument("--recreate", action="store_true", help="Recreate drifted members")
    up_p.add_argument("--force-abandon", action="store_true", help="Allow forced recreation")

    for name, helptext, argname in (
        ("down", "Stop (keep warm) all containers in a fleet", "fleet"),
        ("start", "Start all stopped containers in a fleet", "fleet"),
        ("rm", "Remove all containers in a fleet (destructive)", "fleet"),
        ("stop", "Stop a single running container", "name"),
        ("remove", "Remove a single (stopped) container", "name"),
    ):
        p = sub.add_parser(name, help=helptext)
        p.add_argument(argname, help="Fleet name" if argname == "fleet" else "Container name")
        if name in {"down", "rm"}:
            p.add_argument("--json", action="store_true", help="Emit operation result JSON")
            p.add_argument("--force-abandon", action="store_true", help="Allow forced abandon")
        if name in {"rm", "remove"}:
            p.add_argument("--force", action="store_true", help="Force removal")

    borrow_p = sub.add_parser("borrow", help="Lease a free container to an effort")
    borrow_p.add_argument("effort", help="Effort name (lease holder)")
    borrow_p.add_argument("--container", default=None, help="Borrow a specific container")
    borrow_p.add_argument("--fleet", default=None, help="Restrict to a fleet")
    borrow_p.add_argument("--force", action="store_true", help="Force takeover")
    borrow_p.add_argument("--no-grow", action="store_true", help="Never grow a fleet on demand")

    release_p = sub.add_parser("release", help="Release a lease")
    release_p.add_argument("target", help="Container name or effort name")

    sub.add_parser("leases", help="Show active leases")
    return parser


def _parse_validated(cleaned: Sequence[str]) -> argparse.Namespace:
    parser = _build_validation_parser()
    ns = parser.parse_args(cleaned)
    repository: Path | None = ns.fleet_repository
    if repository is not None and (
        not repository.is_absolute() or not (repository / ".git").exists()
    ):
        parser.error("--fleet-repository requires an absolute checkout root")
    return ns


@contextlib.contextmanager
def _wrap_callable(
    target: Any,
    attr: str,
    wrapper_factory: Callable[[Callable[..., Any]], Callable[..., Any]],
) -> Iterator[None]:
    orig: Callable[..., Any] = getattr(target, attr)
    setattr(target, attr, wrapper_factory(orig))
    try:
        yield
    finally:
        setattr(target, attr, orig)


def _handle_dry_run(verb: str, cleaned: list[str]) -> int:
    if not convergence_enabled():
        print(
            f"[FAIL] agent-containers {verb}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        return 2
    ns = _parse_validated(cleaned)
    from agent_cli_core import DryRunPlan, Tier

    is_destructive = (
        verb in ("rm", "remove")
        or bool(getattr(ns, "recreate", False))
        or bool(getattr(ns, "force_abandon", False))
    )
    tier = Tier.DESTRUCTIVE if is_destructive else Tier.MUTATE
    if verb in ("up", "down", "start", "rm"):
        target = str(ns.fleet)
    elif verb in ("stop", "remove"):
        target = str(ns.name)
    elif verb == "borrow":
        target = str(ns.container or ns.fleet or ns.effort)
    else:
        target = str(ns.target)
    step: dict[str, object] = {"step": f"container-{verb}", "target": target}
    if verb == "borrow":
        step["effort"] = str(ns.effort)
        if getattr(ns, "container", None) is not None:
            step["container"] = str(ns.container)
        if getattr(ns, "fleet", None) is not None:
            step["fleet"] = str(ns.fleet)
    if getattr(ns, "count", None) is not None:
        step["count"] = int(ns.count)
    for bool_opt in ("force", "recreate", "force_abandon", "no_grow"):
        if getattr(ns, bool_opt, False):
            step[bool_opt] = True
    if getattr(ns, "fleet_repository", None) is not None:
        step["fleet_repository"] = str(ns.fleet_repository)
    plan = DryRunPlan(
        action=f"agent-containers {verb}",
        tier=tier,
        target=target,
        steps=(step,),
        reversible=not is_destructive,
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
        return _handle_dry_run(verb, cleaned)
    if raw_fmt is not None:
        if not convergence_enabled():
            print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
            return 2
        if verb == "leases":
            ns = _parse_validated(cleaned)
            from ._invoke import fleet_repository
            from .lease import list_leases

            repository: Path | None = ns.fleet_repository
            token = fleet_repository.set(repository) if repository is not None else None
            try:
                leases = list_leases()
            finally:
                if token is not None:
                    fleet_repository.reset(token)
            lease_rows: list[dict[str, object]] = [
                {
                    "container": entry.container,
                    "effort": entry.effort,
                    "host": entry.host,
                    "pid": entry.pid,
                }
                for entry in leases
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
        try:
            with contextlib.redirect_stdout(buf):
                rc = _call_orig(orig_main, cleaned, args, kwargs)
        except BaseException:
            captured_out = buf.getvalue()
            if captured_out:
                sys.stdout.write(captured_out)
            raise
        out_text = buf.getvalue().strip()
        if out_text:
            try:
                parsed = json.loads(out_text)
                if raw_fmt == "json":
                    print(json.dumps(parsed, indent=2, sort_keys=True))
                else:
                    cols = ("name", "fleet", "state", "lease") if verb == "fleet" else None
                    items = parsed if isinstance(parsed, list) else [parsed]
                    rows = [x for x in items if isinstance(x, Mapping)]
                    _emit_formatted_rows(rows, raw_fmt=raw_fmt, columns=cols)
            except ValueError:
                sys.stdout.write(buf.getvalue())
        return rc

    if verb == "borrow" and convergence_enabled():
        captured_borrow: list[str] = []
        from . import lease as lease_mod

        def _make_borrow_wrapper(orig: Callable[..., Any]) -> Callable[..., Any]:
            def _wrapped(*b_args: Any, **b_kwargs: Any) -> Any:
                lease_obj = orig(*b_args, **b_kwargs)
                name = getattr(lease_obj, "container", None)
                if isinstance(name, str) and name and " " not in name:
                    captured_borrow.clear()
                    captured_borrow.append(name)
                return lease_obj

            return _wrapped

        with _wrap_callable(lease_mod, "borrow", _make_borrow_wrapper):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        if rc in (0, None) and captured_borrow:
            with contextlib.suppress(Exception):
                from agent_cli_core import record_emergent_artifact

                record_emergent_artifact(
                    "container", captured_borrow[0], metadata={"verb": "borrow"}
                )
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
