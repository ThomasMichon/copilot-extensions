"""Real-time CLI re-learning (`MIGRATION_MAP`), KillSwitch subcommand, and agent TUI guard."""

from __future__ import annotations

import difflib
import inspect
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agent_killswitch import run_cli, tripped

AGENT_TTY_GUARD_GUID = "fd8e4b10-5c2a-4e91-8b3d-1a7c9e20f411"
CLI_RELEARN_GUID = "7b3d91e4-6a12-4c88-9f05-2e4a8c1d7b63"

# Known legacy or guessed subcommands mapped to their canonical argv prefix.
MIGRATION_MAP: dict[str, tuple[str, ...]] = {
    "pr-create": ("create-pr",),
    "pr-open": ("create-pr",),
    "open-pr": ("create-pr",),
    "ls": ("list",),
    "worktrees-list": ("list",),
    "rm": ("finalize",),
    "remove": ("finalize",),
    "close-worktree": ("finalize",),
    "pr-checks": ("pr-status",),
    "claims-show": ("claims", "show"),
    "claims-sweep": ("claims", "sweep"),
    "killswitches": ("killswitch",),
    "jobs": ("job",),
    "spaces": ("space",),
}

# Silent permanent aliases that predate MIGRATION_MAP and do not emit a notice.
_SILENT_ALIASES = frozenset({"pr-create"})

_PR_WATCH_SUBVERBS = frozenset(
    {
        "wait",
        "cursor",
        "snapshot",
        "status",
        "threads",
        "diff",
        "population",
        "inventory",
        "snapshot-batch",
        "reply",
        "requeue",
        "checks",
        "subscribe",
        "stop",
        "ownerstatus",
        "-h",
        "--help",
    }
)

_QUICK_PALETTE: dict[str, tuple[str, ...]] = {
    "DATA": (
        "list --json",
        "space list --format jsonl",
        "space at-rest --stdin --format jsonl",
        "space join-prs --stdin --format jsonl",
        "status --json",
        "pull-requests status --json",
        "pull-requests wait --json",
        "claims show --json",
        "repos list --json",
    ),
    "PROC": (
        "job run [--name <n>] [--claim-ref <ref>] -- <cmd...>",
        "job <status|artifacts|collect> [job_id] --json",
        "space finalize-batch --stdin [--dry-run] --json",
        "create --json",
        "pull-requests push --json",
        "pull-requests create --title <t> --body-file <f> --json",
        "pull-requests nudge --json",
        "pull-requests merge --now --json",
        "finalize [--worktree-id <id>] --json",
        "killswitch <status|check|guids|trip|reset>",
    ),
}


def default_registry_path() -> Path | None:
    bundled = Path(__file__).resolve().parent / "metadata" / "killswitches.json"
    if bundled.is_file():
        return bundled
    repo_candidate = Path(__file__).resolve().parents[4] / "schemas" / "killswitch-registry.json"
    return repo_candidate if repo_candidate.is_file() else None


def accepts_kwarg(fn: object, name: str) -> bool:
    """Return True if ``fn`` accepts keyword parameter ``name`` or ``**kwargs``."""
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def consume_force_tty(args: Sequence[str]) -> tuple[list[str], bool]:
    """Strip top-level ``--force-tty`` before ``--`` or a child subcommand."""
    remaining: list[str] = []
    present = False
    passthrough = False
    i = 0
    while i < len(args):
        tok = args[i]
        if passthrough:
            remaining.append(tok)
            i += 1
            continue
        if tok == "--":
            passthrough = True
            remaining.append(tok)
            i += 1
            continue
        if tok == "--force-tty":
            present = True
            i += 1
            continue
        if tok in {"--project", "-p"} and i + 1 < len(args):
            remaining.extend((tok, args[i + 1]))
            i += 2
            continue
        if not tok.startswith("-") and tok not in {"worktrees", "worktree", "agent-worktrees"}:
            passthrough = True
        remaining.append(tok)
        i += 1
    return remaining, present


def apply_migration_map(
    args: list[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> list[str]:
    """Rewrite known legacy/guessed verbs to canonical syntax with a 1-line stderr notice."""
    if not args:
        return args
    head = args[0]
    if head in _SILENT_ALIASES:
        return [*MIGRATION_MAP[head], *args[1:]]
    if head not in MIGRATION_MAP or tripped(CLI_RELEARN_GUID, environ=environ):
        return args
    target = MIGRATION_MAP[head]
    canonical_str = " ".join(target)
    print(
        f"[CLI-UPDATED] '{prog} {head}' moved to '{prog} {canonical_str}'; "
        "update future calls in this session.",
        file=sys.stderr,
    )
    return [*target, *args[1:]]


_HEADLESS_PASSTHROUGH_FLAGS = frozenset({"--acp", "--stdio"})


def _find_worktree_manager_pkg_in_root(root: Path) -> Path | None:
    try:
        candidates = (
            root / "src" / "worktree_manager",
            root / "payload" / "src" / "worktree_manager",
            *root.glob("Lib/site-packages/worktree_manager"),
            *root.glob("lib/python*/site-packages/worktree_manager"),
            *root.glob("venv/Lib/site-packages/worktree_manager"),
            *root.glob("venv/lib/python*/site-packages/worktree_manager"),
            *root.glob(".venv/Lib/site-packages/worktree_manager"),
            *root.glob(".venv/lib/python*/site-packages/worktree_manager"),
        )
        for pkg_dir in candidates:
            if (pkg_dir / "__main__.py").is_file():
                return pkg_dir
    except OSError:
        return None
    return None


def _resolve_wm_root_pkg(wm_root: Path) -> Path | None:
    try:
        marker = wm_root / "current-version"
        if marker.is_file():
            ver = marker.read_text(encoding="utf-8").strip()
            if ver:
                pkg = _find_worktree_manager_pkg_in_root(wm_root / "versions" / ver)
                if pkg is not None:
                    return pkg
        return _find_worktree_manager_pkg_in_root(wm_root)
    except (OSError, UnicodeError):
        return None


def manager_supports_force_tty(
    command: Sequence[str],
    *,
    fallback_prefix: Sequence[str] = (),
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True only when the selected Worktree Manager runtime ships ``killswitch_cli``."""
    env = os.environ if environ is None else environ
    all_tokens = (*command, *fallback_prefix)
    for tok in all_tokens:
        if tok.endswith("runtime_launcher.py"):
            try:
                launcher = Path(tok).expanduser().resolve()
                if launcher.is_file():
                    pkg = _find_worktree_manager_pkg_in_root(launcher.parent.parent)
                    if pkg is not None:
                        return (pkg / "killswitch_cli.py").is_file()
            except OSError:
                pass

    wm_root_env = env.get("WORKTREE_MANAGER_ROOT", "").strip()
    if wm_root_env:
        pkg = _resolve_wm_root_pkg(Path(wm_root_env).expanduser())
        if pkg is not None:
            return (pkg / "killswitch_cli.py").is_file()

    prov_dir_env = env.get("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", "").strip()
    if prov_dir_env:
        try:
            manifest_file = Path(prov_dir_env).expanduser() / "worktree-manager.json"
            if manifest_file.is_file():
                manifest_data = json.loads(manifest_file.read_text(encoding="utf-8"))
                if isinstance(manifest_data, dict):
                    prov_root = manifest_data.get("provider_root")
                    if isinstance(prov_root, str) and prov_root.strip():
                        pkg = _resolve_wm_root_pkg(Path(prov_root).expanduser())
                        if pkg is not None:
                            return (pkg / "killswitch_cli.py").is_file()
        except (OSError, UnicodeError, ValueError):
            pass

    for seq in (command, fallback_prefix):
        if not seq or not seq[0]:
            continue
        first_tok = seq[0]
        if Path(first_tok).name == first_tok:
            resolved_bin = shutil.which(first_tok, path=env.get("PATH"))
            if not resolved_bin:
                continue
            raw_cand = Path(resolved_bin)
        else:
            raw_cand = Path(first_tok).expanduser()
        try:
            if not raw_cand.is_file():
                continue
            cand = raw_cand.resolve()
        except OSError:
            continue
        roots_to_check: list[Path] = []
        for p in (cand.parent, *cand.parents[:3], raw_cand.parent, *raw_cand.parents[:3]):
            if p not in roots_to_check:
                roots_to_check.append(p)
        for root in roots_to_check:
            pkg = _find_worktree_manager_pkg_in_root(root)
            if pkg is not None:
                return (pkg / "killswitch_cli.py").is_file()
        for bin_parent in (raw_cand.parent, cand.parent):
            if bin_parent.name == "bin" and bin_parent.parent.name == ".local":
                pkg = _resolve_wm_root_pkg(bin_parent.parent.parent / ".worktree-manager")
                if pkg is not None:
                    return (pkg / "killswitch_cli.py").is_file()
    return False


def guard_agent_interactive_launch(
    *,
    force_tty: bool,
    passthrough_args: Sequence[str] = (),
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int | None:
    """Refuse accidental interactive Picker/session launch inside an active agent session."""
    if force_tty or tripped(AGENT_TTY_GUARD_GUID, environ=environ):
        return None
    if any(
        tok in _HEADLESS_PASSTHROUGH_FLAGS or tok.startswith("--acp=") for tok in passthrough_args
    ):
        return None
    env = os.environ if environ is None else environ
    if not env.get("COPILOT_AGENT_SESSION_ID", "").strip():
        return None
    if "--json" in passthrough_args:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "interactive-launch-refused-in-agent-session",
                    "prog": prog,
                    "palette": {k: list(v) for k, v in _QUICK_PALETTE.items()},
                }
            )
        )
        return 2
    data_cmds = ", ".join(_QUICK_PALETTE["DATA"][:4])
    proc_cmds = ", ".join(_QUICK_PALETTE["PROC"][:5])
    print(
        f"[CLI-RELEARN] Refusing interactive session/Picker launch ('{prog}') inside an "
        "active Copilot agent session (COPILOT_AGENT_SESSION_ID is set).\n"
        f"  [DATA] {data_cmds}\n"
        f"  [PROC] {proc_cmds}\n"
        "  (Pass --force-tty only when a human explicitly requested an interactive TUI.)",
        file=sys.stderr,
    )
    return 2


def check_pr_watch_relearn(
    rest: Sequence[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int | None:
    """Emit a syntax hint when ``pr-watch`` is called without a subverb (e.g. ``pr-watch 123``)."""
    if not rest or rest[0] in _PR_WATCH_SUBVERBS or tripped(CLI_RELEARN_GUID, environ=environ):
        return None
    first = rest[0]
    if first.isdigit() or ("/" in first and not first.startswith("-")):
        pr_hint = (
            first
            if first.isdigit()
            else (rest[1] if len(rest) > 1 and rest[1].isdigit() else "<pr>")
        )
        repo_hint = first if "/" in first else "<owner/repo>"
        if "--json" in rest:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "missing-pr-watch-subverb",
                        "expected": f"{prog} pr-watch wait {repo_hint} {pr_hint} --json",
                        "one_shot_alternative": f"{prog} pr-status --json",
                    }
                )
            )
            return 2
        print(
            f"[CLI-RELEARN] '{prog} pr-watch {first}' requires an explicit subcommand.\n"
            f"  Blocking wait: {prog} pr-watch wait {repo_hint} {pr_hint} [--json]\n"
            f"  One-shot read: {prog} pr-status --json",
            file=sys.stderr,
        )
        return 2
    return None


def render_unknown_subcommand(
    unknown: str,
    rest: Sequence[str],
    known_verbs: Sequence[str],
    *,
    prog: str = "agent-worktrees",
    environ: Mapping[str, str] | None = None,
) -> int:
    """Render a structured Re-Learn Card for an unrecognized subcommand."""
    if tripped(CLI_RELEARN_GUID, environ=environ):
        print(f"  \u2717 Unknown subcommand: {unknown}", file=sys.stderr)
        print(f"  \u2717 Run '{prog} --help' for available commands.", file=sys.stderr)
        return 1

    candidates = sorted(
        {v for v in (*known_verbs, *MIGRATION_MAP.keys()) if re.match(r"^[a-z0-9][a-z0-9-]*$", v)}
    )
    suggestions = difflib.get_close_matches(unknown.lower(), candidates, n=4, cutoff=0.5)
    if "--json" in rest:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": "unknown-subcommand",
                    "unknown": unknown,
                    "suggestions": suggestions,
                    "palette": {k: list(v) for k, v in _QUICK_PALETTE.items()},
                }
            )
        )
        return 2

    did_you_mean = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    print(
        f"[CLI-RELEARN] Unknown subcommand '{unknown}'.{did_you_mean}\n"
        f"  [DATA] {', '.join(_QUICK_PALETTE['DATA'])}\n"
        f"  [PROC] {', '.join(_QUICK_PALETTE['PROC'])}",
        file=sys.stderr,
    )
    return 2


def cmd_killswitch_dispatch(rest: Sequence[str]) -> int:
    return run_cli(
        rest,
        prog="agent-worktrees killswitch",
        registry_path=default_registry_path(),
    )


def dispatch_orchestration_verb(args_list: Sequence[str]) -> int | None:
    if not args_list:
        return None
    head, tail = args_list[0], list(args_list[1:])
    if head == "killswitch":
        return cmd_killswitch_dispatch(tail)
    if head == "job":
        from . import job_orchestration_cli

        return job_orchestration_cli.cmd_job_dispatch(tail)
    if head == "space":
        from . import space_pipeline_cli

        return space_pipeline_cli.cmd_space_dispatch(tail)
    return None


def run_bare_front_door(
    has_project: bool,
    dispatcher: Callable[..., int],
    *,
    force_tty: bool = False,
    is_noninteractive: Callable[[], bool] | None = None,
    is_headless: Callable[[], bool] | None = None,
) -> int:
    if accepts_kwarg(dispatcher, "guard_agent_session"):
        return dispatcher(has_project, force_tty=force_tty, guard_agent_session=True)
    if is_noninteractive is not None and is_noninteractive():
        return (
            dispatcher(has_project, force_tty=force_tty)
            if accepts_kwarg(dispatcher, "force_tty")
            else dispatcher(has_project)
        )
    if has_project and is_headless is not None and is_headless():
        return (
            dispatcher(has_project, force_tty=force_tty)
            if accepts_kwarg(dispatcher, "force_tty")
            else dispatcher(has_project)
        )
    guarded = guard_agent_interactive_launch(force_tty=force_tty)
    if guarded is not None:
        return guarded
    if accepts_kwarg(dispatcher, "force_tty"):
        return dispatcher(has_project, force_tty=force_tty)
    return dispatcher(has_project)
