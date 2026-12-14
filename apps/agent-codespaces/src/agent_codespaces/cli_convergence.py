"""Wave 4F1 CLI convergence for ``agent-codespaces`` onto ``agent-cli-core``."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys
from collections.abc import Callable, Iterator, Mapping, Sequence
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
    {"create", "delete", "finalize", "borrow", "release", "stop"}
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


def _build_dry_run_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-codespaces",
        description="GitHub Codespaces lifecycle, SSH, and credential relay",
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging")
    parser.add_argument(
        "--project", "-p", dest="project", default=None, metavar="REPO",
        help="Resolve as if the cwd were inside REPO's checkout",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    create_p = sub.add_parser("create", help="Create a CodeSpace and run post-create provisioning")
    create_p.add_argument("repo", help="Repository (owner/name)")
    create_p.add_argument("--branch", default=None, help="Branch to create the CodeSpace on")
    create_p.add_argument(
        "--display-name", dest="display_name", default=None, help="Display name for the CodeSpace",
    )
    create_p.add_argument(
        "--devcontainer-path", dest="devcontainer_path", default=None,
        help="Devcontainer config to build from",
    )
    create_p.add_argument("--no-wait", action="store_true", help="Don't wait for Available")
    create_p.add_argument("--timeout", type=float, default=300.0, help="Seconds to wait")
    create_p.add_argument(
        "--force-create", dest="force_create", action="store_true",
        help="Skip the reuse-before-create / budget guard",
    )

    delete_p = sub.add_parser("delete", help="Delete a CodeSpace")
    delete_p.add_argument("name", help="CodeSpace name")
    delete_p.add_argument("--force", action="store_true", help="Force deletion")
    delete_p.add_argument(
        "--no-sync", action="store_true", help="Skip pre-delete Copilot session recovery",
    )

    finalize_p = sub.add_parser("finalize", help="Gracefully close out a CodeSpace")
    finalize_p.add_argument("name", help="CodeSpace name")
    finalize_p.add_argument("--delete", action="store_true", help="Delete after recovery")
    finalize_p.add_argument("--force", action="store_true", help="Force finalize/deletion")
    finalize_p.add_argument("--timeout", type=float, default=300.0, help="Session pull timeout")
    finalize_p.add_argument(
        "--picker-progress", dest="picker_progress", action="store_true",
        help="Emit NDJSON progress envelope",
    )

    borrow_p = sub.add_parser("borrow", help="Advisory-lease a CodeSpace to an effort")
    borrow_p.add_argument("effort", help="Effort/worktree name (lease holder)")
    borrow_p.add_argument("codespace", help="CodeSpace name to borrow")
    borrow_p.add_argument("--force", action="store_true", help="Force takeover")

    release_p = sub.add_parser("release", help="Release a CodeSpace lease")
    release_p.add_argument("target", help="CodeSpace name or effort name")

    stop_p = sub.add_parser("stop", help="Gracefully stop a CodeSpace")
    stop_p.add_argument("name", help="CodeSpace name")
    stop_p.add_argument(
        "--no-sync", action="store_true", help="Skip pre-stop Copilot session recovery",
    )
    stop_p.add_argument("--force", action="store_true", help="Force stop")
    stop_p.add_argument("--timeout", type=float, default=300.0, help="Session pull timeout")
    return parser


def _handle_dry_run(verb: str, cleaned: list[str]) -> int:
    if not convergence_enabled():
        print(
            f"[FAIL] agent-codespaces {verb}: --dry-run is disabled by killswitch; "
            "refusing to execute a real mutation.",
            file=sys.stderr,
        )
        return 2
    ns = _build_dry_run_parser().parse_args(cleaned)
    from agent_cli_core import DryRunPlan, Tier

    is_destructive = verb == "delete" or (verb == "finalize" and bool(ns.delete))
    if verb == "create":
        target = str(ns.repo)
    elif verb == "borrow":
        target = str(ns.codespace)
    elif verb == "release":
        target = str(ns.target)
    else:
        target = str(ns.name)
    step: dict[str, object] = {"step": f"codespace-{verb}", "target": target}
    if verb == "borrow":
        step["effort"] = str(ns.effort)
    for str_opt in ("branch", "display_name", "devcontainer_path", "project"):
        val = getattr(ns, str_opt, None)
        if val is not None:
            step[str_opt] = str(val)
    for bool_opt in (
        "force",
        "force_create",
        "no_wait",
        "no_sync",
        "delete",
        "picker_progress",
    ):
        if getattr(ns, bool_opt, False):
            step[bool_opt] = True
    if verb in ("create", "finalize", "stop") and getattr(ns, "timeout", None) is not None:
        step["timeout"] = float(ns.timeout)
    steps: list[dict[str, object]] = [step]
    if verb == "create":
        from . import status as status_mod

        try:
            prunable = [
                rec.codespace
                for rec in sorted(
                    status_mod.list_by_state(status_mod.STATE_PRUNABLE),
                    key=lambda s: s.state_at,
                )
            ]
            recovered = [
                rec.codespace
                for rec in sorted(
                    status_mod.list_by_state(status_mod.STATE_RECOVERED),
                    key=lambda s: s.state_at,
                )
            ]
            reclaim_unknown = False
        except Exception:
            prunable = []
            recovered = []
            reclaim_unknown = True
        if prunable or reclaim_unknown:
            is_destructive = True
            reclaim_step: dict[str, object] = {
                "step": "codespace-quota-reclaim",
                "conditional": "on_total_codespace_quota",
                "effect": "delete",
                "candidates": prunable,
            }
            if reclaim_unknown:
                reclaim_step["status"] = "unknown_prunable_inventory"
            steps.append(reclaim_step)
        stop_candidates = [*prunable, *[c for c in recovered if c not in prunable]]
        if stop_candidates:
            steps.append(
                {
                    "step": "codespace-running-quota-reclaim",
                    "conditional": "on_running_codespace_quota",
                    "effect": "stop",
                    "candidates": stop_candidates,
                }
            )
    tier = Tier.DESTRUCTIVE if is_destructive else Tier.MUTATE
    plan = DryRunPlan(
        action=f"agent-codespaces {verb}",
        tier=tier,
        target=target,
        steps=tuple(steps),
        reversible=not is_destructive,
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


def _record_codespace_artifact(verb: str, cs_name: str) -> None:
    if not convergence_enabled() or not cs_name or " " in cs_name:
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
        return _handle_dry_run(verb, cleaned)
    if raw_fmt is not None:
        if not convergence_enabled():
            print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
            return 2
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
                _emit_formatted(verb, out_text, raw_fmt)
            except ValueError:
                sys.stdout.write(buf.getvalue())
        return rc

    if verb == "create" and convergence_enabled():
        def _record_if_valid(value: object) -> None:
            if isinstance(value, str) and value and " " not in value:
                _record_codespace_artifact("create", value)

        main_mod: Any = sys.modules.get(orig_main.__module__)
        if main_mod is None or not hasattr(main_mod, "create_codespace"):
            from . import __main__ as main_mod
        from . import reuse as reuse_mod

        def _make_create_wrapper(orig: Callable[..., Any]) -> Callable[..., Any]:
            def _wrapped(*c_args: Any, **c_kwargs: Any) -> Any:
                info = orig(*c_args, **c_kwargs)
                _record_if_valid(getattr(info, "name", None))
                return info

            return _wrapped

        def _make_reuse_wrapper(orig: Callable[..., Any]) -> Callable[..., Any]:
            def _wrapped(decision: Any, *r_args: Any, **r_kwargs: Any) -> Any:
                res = orig(decision, *r_args, **r_kwargs)
                if res == 0:
                    _record_if_valid(getattr(decision, "codespace", None))
                return res

            return _wrapped

        with (
            _wrap_callable(main_mod, "create_codespace", _make_create_wrapper),
            _wrap_callable(reuse_mod, "reuse_for_create", _make_reuse_wrapper),
        ):
            return _call_orig(orig_main, cleaned, args, kwargs)

    if verb == "borrow" and convergence_enabled():
        captured_borrow: list[str] = []
        from . import lease as lease_mod

        def _make_borrow_wrapper(orig: Callable[..., Any]) -> Callable[..., Any]:
            def _wrapped(*b_args: Any, **b_kwargs: Any) -> Any:
                lease_obj = orig(*b_args, **b_kwargs)
                name = getattr(lease_obj, "codespace", None)
                if isinstance(name, str) and name and " " not in name:
                    captured_borrow.clear()
                    captured_borrow.append(name)
                return lease_obj

            return _wrapped

        with _wrap_callable(lease_mod, "borrow", _make_borrow_wrapper):
            rc = _call_orig(orig_main, cleaned, args, kwargs)
        if rc in (0, None) and captured_borrow:
            _record_codespace_artifact("borrow", captured_borrow[0])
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
