"""Receipt-scoped retirement of supplementary applications this Manager installed.

Only a receipt whose registration is authoritatively absent or disabled for its recorded owner
(the same canonical source repository) is retired. Malformed, unavailable, conflicting or
unknown sources retain the installation: disappearance is never a removal request.

Removal is application-owned: the selected generation's ``install.py uninstall`` reaches the
application's declared ``remove`` callback through an interpreter outside the installation.
That owner withdraws its publications (launchers, selection) and reclaims its slot; data and
configuration outside the slot are never touched here. The receipt is removed only after the
installation is confirmed gone.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, cast

from . import supplementary_install as si
from . import supplementary_roster as roster

# (context, application name, selected slot, removal workspace, timeout seconds) -> owner result
Remove = Callable[[si.Context, str, Path, Path, float], Mapping[str, object]]

_RETIRED_STATES = frozenset({"disabled"})


@dataclass
class Outcome:
    id: str
    action: str  # retire | retired | retain | failed
    reasons: list[str] = field(default_factory=list)
    name: str = ""
    generation: str | None = None

    def report(self) -> dict[str, object]:
        record: dict[str, object] = {"id": self.id, "action": self.action, "name": self.name}
        if self.reasons:
            record["reasons"] = list(self.reasons)
        if self.generation is not None:
            record["generation"] = self.generation
        return record


# --- decision ---------------------------------------------------------------------------------


def _owner(key: str) -> tuple[str, str, str, str] | None:
    """``(kind, plugin, repository, name)`` parsed from a qualified installable id."""
    match = re.fullmatch(r"plugin:([^@/]+)@([^/]+/[^/]+)/([^/]+)", key)
    if match:
        return "plugin", match[1], match[2], match[3]
    match = re.fullmatch(r"repository:([^/]+/[^/]+)/([^/:]+)", key)
    if match:
        return "repository", "", match[1], match[2]
    return None


def decide(key: str, receipt: Mapping[str, Any], result: Mapping[str, object]) -> tuple[bool, str]:
    """``(retire, reason)`` for one receipt against an already derived roster."""
    owner = _owner(key)
    source = receipt.get("source")
    repository = source.get("repository") if isinstance(source, dict) else None
    if owner is None:
        return False, "unknown receipt identity; retained"
    kind, plugin, owner_repository, _name = owner
    if repository != owner_repository:
        return False, f"receipt source {repository} is not its owner {owner_repository}; retained"
    sources = cast("Mapping[str, Mapping[str, object]]", result["sources"])
    rows = cast("list[dict[str, object]]", result["installables"])
    by_id = {str(row["id"]): row for row in rows}
    if kind == "repository":
        outcome = sources.get(f"repository:{owner_repository}")
        if outcome is None:
            return False, f"repository {owner_repository} was not supplied; its registrations are unknown"
        state = outcome.get("state")
        if state == "malformed":
            return False, f"repository {owner_repository} manifest is malformed; retained"
        if state == "none":
            return True, f"repository {owner_repository} lists no installables"
        if key in by_id:
            return _row_decision(by_id[key])
        prefix = f"repository:{owner_repository}:"
        if any(row_id.startswith(prefix) and by_id[row_id]["state"] == "malformed" for row_id in by_id):
            return False, f"a registration of {owner_repository} is malformed; retained"
        return True, f"registration absent from repository {owner_repository}"
    # Plugin receipts: every composed selection of this plugin name must be authoritative.
    if any("@" not in outcome_key or not outcome_key.split("@", 1)[0] for outcome_key in sources
           if not outcome_key.startswith("repository:")):
        return False, "a malformed plugin selection makes the roster indeterminate; retained"
    selections = {
        outcome_key: outcome for outcome_key, outcome in sources.items()
        if not outcome_key.startswith("repository:") and outcome_key.split("@", 1)[0] == plugin
    }
    for outcome_key, outcome in sorted(selections.items()):
        state = outcome.get("state")
        if state in {"source-unavailable", "malformed"}:
            return False, f"{outcome_key} is {state}; retained"
        if state == "disabled" and not outcome.get("repository"):
            return False, f"{outcome_key} is disabled but its source cannot be confirmed; retained"
    bound = {
        outcome_key: outcome for outcome_key, outcome in selections.items()
        if outcome.get("repository") == owner_repository
    }
    if not bound:
        return True, f"plugin {plugin} is no longer selected from {owner_repository}"
    if all(outcome.get("state") == "disabled" for outcome in bound.values()):
        return True, f"plugin {plugin} is disabled"
    if key in by_id:
        return _row_decision(by_id[key])
    if any(by_id.get(outcome_key, {}).get("state") == "malformed" for outcome_key in bound):
        return False, f"plugin {plugin}'s registration is malformed; retained"
    return True, f"registration absent from plugin {plugin}"


def _row_decision(row: Mapping[str, object]) -> tuple[bool, str]:
    state = str(row["state"])
    if state in _RETIRED_STATES:
        return True, f"registration is {state}"
    return False, f"registration is {state}; retained"


# --- removal ----------------------------------------------------------------------------------


def _workspace(ctx: si.Context, key: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", key)
    return ctx.state_dir / "retire" / safe / "workspace"


def default_remove(ctx: si.Context, name: str, slot: Path, workspace: Path, timeout: float) -> Mapping[str, object]:
    """Run the installed provider's ``uninstall`` from Manager's interpreter, outside the app."""
    from .footprint_migration_services import bin_dir

    argv = [
        sys.executable, "-I", "-X", "utf8", "-B", str(slot / "install.py"), "uninstall",
        "--workspace", str(workspace), "--global-bin", str(bin_dir(ctx.home)),
        "--timeout", str(min(timeout, 600.0)),
    ]
    completed = subprocess.run(
        argv, cwd=str(ctx.state_dir), capture_output=True, text=True, timeout=min(timeout, 600.0) + 30,
        check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise RuntimeError(f"{name} removal exited {completed.returncode}: {detail[-1] if detail else ''}")
    lines = completed.stdout.strip().splitlines()
    try:
        result = json.loads(lines[-1]) if lines else {}
    except ValueError:
        result = {}
    return result if isinstance(result, dict) else {}


def _delete_receipt(ctx: si.Context, key: str, generation: object) -> None:
    from .config_write_lock import config_write_lock

    with config_write_lock(ctx.receipts_path):
        receipts = si.load_receipts(ctx)
        current = receipts.get(key)
        if current is None:
            return
        if current.get("generation") != generation:
            raise ValueError(f"receipt {key} changed concurrently; re-plan")
        del receipts[key]
        si._write_receipts(ctx, receipts)


def _retire_one(
    ctx: si.Context, key: str, receipt: Mapping[str, Any], outcome: Outcome, *,
    remove: Remove, timeout: float,
) -> None:
    from .footprint_migration_services import launcher_files

    name = str(receipt.get("name", ""))
    commands = [str(command) for command in receipt.get("commands", [])]
    selected = si.selected_declaration(ctx, name)
    root = ctx.apps_root / name
    if selected is None:
        if root.exists() or launcher_files(ctx.home, commands):
            outcome.action = "retain"
            outcome.reasons.append("installation is partially present without a selected generation; retained")
            return
        _delete_receipt(ctx, key, receipt.get("generation"))
        outcome.action = "retired"
        outcome.reasons.append("installation was already absent; receipt removed")
        return
    version, declaration = selected
    if version != receipt.get("generation") or declaration.get("name") != name:
        outcome.action = "retain"
        outcome.reasons.append(f"selected generation {version} is not the recorded {receipt.get('generation')}")
        return
    if not isinstance(declaration.get("remove"), str):
        outcome.action = "retain"
        outcome.reasons.append(
            "application declares no owned removal callback ([tool.copilot-extensions.application] remove)"
            + ("; its service cannot be quiesced" if declaration.get("start") else "")
            + "; retained"
        )
        return
    workspace = _workspace(ctx, key)
    workspace.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        remove(ctx, name, root / "versions" / version, workspace, timeout)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.action = "failed"
        outcome.reasons.append(f"application-owned removal failed; receipt kept: {error}")
        return
    leftovers = launcher_files(ctx.home, commands)
    if si.selected_declaration(ctx, name) is not None or leftovers:
        outcome.action = "failed"
        outcome.reasons.append("removal reported success but the selection or launchers remain; receipt kept")
        return
    _delete_receipt(ctx, key, receipt.get("generation"))
    shutil.rmtree(workspace.parent, ignore_errors=True)
    outcome.action = "retired"


def retire(
    ctx: si.Context, harness: Path, repositories: Sequence[Path] = (), ids: Iterable[str] = (), *,
    dry_run: bool = False, timeout: float = 600.0, remove: Remove = default_remove,
) -> tuple[int, dict[str, object]]:
    """Retire receipts whose registrations are authoritatively gone; never writes on ``dry_run``."""
    receipts = si.load_receipts(ctx)
    wanted = list(ids)
    unknown = [key for key in wanted if key not in receipts]
    if unknown:
        return si.EXIT_BLOCKED, {"error": f"no supplementary receipt: {', '.join(unknown)}", "installables": []}
    selected = {key: receipts[key] for key in (wanted or sorted(receipts))}
    try:
        result = roster.plan(harness, repositories, platform=ctx.platform)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        rows = [
            Outcome(key, "retain", [f"roster could not be derived; retained: {error}"], str(receipt.get("name", "")))
            for key, receipt in selected.items()
        ]
        return si.EXIT_BLOCKED, {"dry_run": dry_run, "installables": [row.report() for row in rows]}
    live = {
        str(row["id"]): row for row in cast("list[dict[str, object]]", result["installables"])
        if row["state"] not in _RETIRED_STATES
    }
    outcomes: list[Outcome] = []
    for key, receipt in selected.items():
        outcome = Outcome(key, "retain", name=str(receipt.get("name", "")), generation=receipt.get("generation"))
        outcomes.append(outcome)
        retiring, reason = decide(key, receipt, result)
        outcome.reasons.append(reason)
        dependents = sorted(row_id for row_id, row in live.items() if key in cast("list[str]", row.get("dependencies", [])))
        if retiring and dependents:
            retiring = False
            outcome.reasons.append(f"still required by {', '.join(dependents)}; retained")
        if not retiring:
            continue
        outcome.action = "retire"
        if dry_run:
            continue
        _retire_one(ctx, key, receipt, outcome, remove=remove, timeout=timeout)
    code = si.EXIT_FAILED if any(outcome.action == "failed" for outcome in outcomes) else si.EXIT_OK
    return code, {"dry_run": dry_run, "installables": [outcome.report() for outcome in outcomes]}


def text(report: Mapping[str, object]) -> str:
    lines = [
        f"{row['action']:<8} {row['id']}" + (f" ({'; '.join(row['reasons'])})" if row.get("reasons") else "")
        for row in cast("list[dict[str, Any]]", report.get("installables", []))
    ]
    if "error" in report:
        lines.append(f"error: {report['error']}")
    return "\n".join(lines) if lines else "no supplementary receipts"


def add_parser(commands: Any, sources: Callable[..., None]) -> None:
    retiring = commands.add_parser(
        "retire", allow_abbrev=False, help="retire installed receipts whose registration is gone",
    )
    retiring.add_argument("ids", nargs="*", metavar="ID")
    sources(retiring, required=True)
    retiring.add_argument("--dry-run", "-n", action="store_true")
    retiring.add_argument("--timeout", type=float, default=600.0)
    retiring.add_argument("--json", action="store_true")


def run(args: Any, ctx: si.Context, error: Callable[[str], None]) -> tuple[int, dict[str, object]]:
    if not math.isfinite(args.timeout) or not 0 < args.timeout <= 600:
        error("--timeout must be finite seconds in (0, 600]")
    return retire(ctx, args.harness, args.repository, args.ids, dry_run=args.dry_run, timeout=args.timeout)

