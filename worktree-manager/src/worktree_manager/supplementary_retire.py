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
import contextlib
from dataclasses import dataclass, field
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, cast

from . import supplementary_documents as documents, supplementary_install as si
from . import supplementary_identity as effective, supplementary_roster as roster

_OWNER = "owner.json"

# (context, application name, owned install.py, removal workspace, timeout seconds) -> owner result
Remove = Callable[[si.Context, str, Path, Path, float], Mapping[str, object]]
Holders = Callable[[Mapping[str, Mapping[str, Any]]], list[str]]
# The roster's effective identity per qualified id (aliases already merged, excluded rows set aside).
Rows = Mapping[str, Mapping[str, object]]


def effective_rows(result: Mapping[str, object]) -> dict[str, dict[str, object]]:
    rows = effective.unique(cast("list[dict[str, object]]", result["installables"]))
    return {str(row["id"]): row for row in rows}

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
    # The roster's own grammar: a repository identity may be ``owner/name`` or a bare checkout name.
    name, repository = roster._NAME.pattern, roster._REPOSITORY
    match = re.fullmatch(rf"plugin:({name})@({repository})/({name})", key)
    if match:
        return "plugin", match[1], match[2], match[3]
    match = re.fullmatch(rf"repository:({repository})/({name})", key)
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
    kind, plugin, owner_repository, name = owner
    if receipt.get("name") != name:
        # Removal acts on the receipt's name, so it must be the application the identity names.
        return False, f"receipt name {receipt.get('name')} is not its identity's {name}; retained"
    if repository != owner_repository:
        return False, f"receipt source {repository} is not its owner {owner_repository}; retained"
    sources = cast("Mapping[str, Mapping[str, object]]", result["sources"])
    # An identity with no member applicable to this host is as good as absent.
    by_id = {k: row for k, row in effective_rows(result).items() if row["state"] != "not-applicable"}
    if kind == "repository":
        outcome = sources.get(f"repository:{owner_repository}")
        if outcome is None:
            return False, f"repository {owner_repository} was not supplied; its registrations are unknown"
        state = outcome.get("state")
        if state == "malformed":
            return False, f"repository {owner_repository} manifest is malformed; retained"
        if state == "source-unavailable":
            return False, f"repository {owner_repository} could not be read; retained"
        if state == "none":
            return True, f"repository {owner_repository} lists no installables"
        if _unresolved_owned(by_id, "", owner_repository):
            return False, f"a registration of {owner_repository} is malformed or unavailable; retained"
        if key in by_id:
            return _row_decision(by_id[key])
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
    if _unresolved_owned(by_id, plugin, owner_repository):
        return False, f"plugin {plugin}'s registration is malformed or unavailable; retained"
    if key in by_id:
        return _row_decision(by_id[key])
    return True, f"registration absent from plugin {plugin}"


def _unresolved_owned(rows: Rows, plugin: str, repository: str) -> bool:
    """Whether the owner (``plugin`` from ``repository``, or the repository itself when ``plugin``
    is empty) produced any malformed or unavailable applicable row, of any id.

    Such a row may be the receipt's own registration under another name (a rename, a repeated
    manifest path, a field that failed to parse), so the owner's other receipts cannot be
    confirmed absent: retirement is owner-scoped, never decided by id or id prefix.
    """
    for row in rows.values():
        source = row.get("source")
        source = cast("Mapping[str, object]", source) if isinstance(source, dict) else {}
        owned = source.get("repository") == repository and (
            source.get("plugin") == plugin if plugin else "plugin" not in source
        )
        if owned and (row["state"] in effective.UNRESOLVED_STATES or row.get("unresolved_members")):
            return True
    return False


def _selections(row: Mapping[str, object]) -> list[str]:
    selections = row.get("selections")
    return [str(item) for item in cast("list[object]", selections)] if isinstance(selections, list) else []


def _row_decision(row: Mapping[str, object]) -> tuple[bool, str]:
    # The effective identity already merged its aliases by the roster's one rule: only when every
    # applicable alias is disabled may it retire; a malformed or ambiguous identity is retained.
    state = str(row["state"])
    if state not in _RETIRED_STATES and len(_selections(row)) > 1 and row.get("error"):
        return False, f"{row['error']}; retained"
    if state in _RETIRED_STATES:
        return True, f"registration is {state}"
    return False, f"registration is {state}; retained"


# --- removal ----------------------------------------------------------------------------------


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _key_root(ctx: si.Context, key: str) -> Path:
    """Collision-free per-receipt removal state: distinct qualified IDs never share a directory."""
    return ctx.state_dir / "retire" / _digest(key)


def _workspace(ctx: si.Context, key: str, receipt: Mapping[str, Any]) -> Path:
    """The removal workspace bound to the receipt's generation; retained controls act on that slot."""
    return _key_root(ctx, key) / _digest(str(receipt.get("generation"))) / "workspace"


def _owner_record(generation_dir: Path) -> dict[str, str] | None:
    """The ``{id, generation}`` a removal recorded before it ran, or ``None`` when unreadable."""
    try:
        document = documents.load_json((generation_dir / _OWNER).read_bytes())
    except (OSError, ValueError):
        return None
    if not isinstance(document, dict) or not all(isinstance(document.get(k), str) for k in ("id", "generation")):
        return None
    return {"id": document["id"], "generation": document["generation"]}


def _record_owner(ctx: si.Context, key: str, receipt: Mapping[str, Any]) -> None:
    generation_dir = _workspace(ctx, key, receipt).parent
    generation_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = {"id": key, "generation": str(receipt.get("generation"))}
    if _owner_record(generation_dir) == record:
        return
    temporary = generation_dir / f".{_OWNER}.{os.getpid()}.tmp"
    temporary.write_text(json.dumps(record, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, generation_dir / _OWNER)


def _superseded(ctx: si.Context, key: str, receipt: Mapping[str, Any]) -> list[str]:
    """Retained removal state never resumed: other generations of this ID, or unverified layouts."""
    root = _key_root(ctx, key)
    current = _workspace(ctx, key, receipt).parent.name
    stale = []
    try:
        entries = sorted(entry for entry in root.iterdir() if entry.name != current)
    except OSError:
        entries = []
    for entry in entries:
        record = _owner_record(entry)
        verified = record is not None and record["id"] == key
        stale.append(f"{entry} (generation {record['generation']})" if verified and record else f"{entry} (unverified)")
    # The earlier, unreleased lossy layout may belong to another owner whose name encodes alike.
    legacy = ctx.state_dir / "retire" / re.sub(r"[^A-Za-z0-9._-]", "_", key)
    if os.path.lexists(legacy):
        stale.append(f"{legacy} (unverified legacy layout)")
    return stale


def _retained_controls(workspace: Path) -> Path | None:
    """An unfinished owned removal's retained ``install.py``; its retry needs no surviving slot."""
    for controls in ("packet", "helper"):
        installer = workspace / controls / "install.py"
        if installer.is_file():
            return installer
    return None


def _publications(ctx: si.Context, name: str, commands: Iterable[str]) -> list[Path]:
    """Selection marker and launchers that still publish ``name``, including dangling links."""
    from .footprint_migration_services import launcher_files
    from .self_install import MARKER

    marker = ctx.apps_root / name / MARKER
    return ([marker] if os.path.lexists(marker) else []) + launcher_files(ctx.home, commands)


def default_remove(
    ctx: si.Context, name: str, installer: Path, workspace: Path, timeout: float,
) -> Mapping[str, object]:
    """Run an application-owned ``install.py uninstall`` from Manager's interpreter, outside the app."""
    from agent_procutil import no_window_kwargs

    from .footprint_migration_services import bin_dir

    argv = [
        sys.executable, "-I", "-X", "utf8", "-B", str(installer), "uninstall",
        "--workspace", str(workspace), "--global-bin", str(bin_dir(ctx.home)),
        "--timeout", str(min(timeout, 600.0)),
    ]
    completed = subprocess.run(
        argv, cwd=str(ctx.state_dir), capture_output=True, text=True, timeout=min(timeout, 600.0) + 30,
        check=False, **no_window_kwargs(),
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip().splitlines()
        raise RuntimeError(f"{name} removal exited {completed.returncode}: {detail[-1] if detail else ''}")
    lines = completed.stdout.strip().splitlines()
    try:
        result = documents.load_json(lines[-1]) if lines else {}
    except ValueError:
        result = {}
    return result if isinstance(result, dict) else {}


def _delete_receipt(
    ctx: si.Context, key: str, receipt: Mapping[str, Any], token: str, holders: Holders,
) -> None:
    """Delete exactly the retired receipt after re-validating ownership under the receipt lock."""
    from . import supplementary_ownership as ownership

    ownership.finish(ctx, key, receipt, token, holders)


@dataclass(frozen=True)
class _Step:
    action: str  # remove | drop | retain
    reason: str = ""
    installer: Path | None = None
    notes: tuple[str, ...] = ()


def _plan_removal(ctx: si.Context, key: str, receipt: Mapping[str, Any]) -> _Step:
    """The read-only removal decision shared by ``--dry-run`` and the real retirement.

    Only the current receipt generation's retained controls resume; another generation's
    unfinished removal targets a superseded slot, so it is reported and kept, never run or deleted.
    """
    step = _plan_current(ctx, key, receipt)
    stale = _superseded(ctx, key, receipt)
    if not stale:
        return step
    note = "superseded removal state retained (not resumed): " + ", ".join(stale)
    return _Step(step.action, step.reason, step.installer, (note,))


def _plan_current(ctx: si.Context, key: str, receipt: Mapping[str, Any]) -> _Step:
    name = str(receipt.get("name", ""))
    workspace = _workspace(ctx, key, receipt)
    if os.path.lexists(workspace.parent) and _owner_record(workspace.parent) != {
        "id": key, "generation": str(receipt.get("generation")),
    }:
        return _Step("retain", f"removal state at {workspace.parent} has no matching owner record; retained (not run)")
    retained = _retained_controls(workspace)
    if retained is not None:
        return _Step("remove", "resuming the retained application-owned removal", retained)
    if os.path.lexists(workspace):
        return _Step("retain", "removal workspace is partial without retained controls; retained")
    selected = si.selected_declaration(ctx, name)
    commands = [str(command) for command in receipt.get("commands", [])]
    if selected is None:
        if os.path.lexists(ctx.apps_root / name) or _publications(ctx, name, commands):
            return _Step("retain", "installation is partially present without a selected generation; retained")
        return _Step("drop", "installation was already absent; receipt removed")
    version, declaration = selected
    if version != receipt.get("generation") or declaration.get("name") != name:
        return _Step("retain", f"selected generation {version} is not the recorded {receipt.get('generation')}")
    if not isinstance(declaration.get("remove"), str):
        return _Step(
            "retain",
            "application declares no owned removal callback ([tool.copilot-extensions.application] remove)"
            + ("; its service cannot be quiesced" if declaration.get("start") else "") + "; retained",
        )
    return _Step("remove", installer=ctx.apps_root / name / "versions" / version / "install.py")


def _retire_one(
    ctx: si.Context, key: str, receipt: Mapping[str, Any], step: _Step, outcome: Outcome, *,
    remove: Remove, timeout: float, token: str, holders: Holders,
) -> None:
    name = str(receipt.get("name", ""))
    commands = [str(command) for command in receipt.get("commands", [])]
    if step.action == "drop":
        _finalize(ctx, key, receipt, outcome, token, holders)
        return
    assert step.installer is not None
    workspace = _workspace(ctx, key, receipt)
    try:
        _record_owner(ctx, key, receipt)
        remove(ctx, name, step.installer, workspace, timeout)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        outcome.action = "failed"
        outcome.reasons.append(f"application-owned removal failed; receipt kept: {error}")
        return
    if _publications(ctx, name, commands):
        outcome.action = "failed"
        outcome.reasons.append("removal reported success but the selection or launchers remain; receipt kept")
        return
    if _finalize(ctx, key, receipt, outcome, token, holders):
        shutil.rmtree(workspace.parent, ignore_errors=True)
        with contextlib.suppress(OSError):
            workspace.parent.parent.rmdir()  # kept while superseded generations remain


def _finalize(
    ctx: si.Context, key: str, receipt: Mapping[str, Any], outcome: Outcome, token: str, holders: Holders,
) -> bool:
    """Delete the receipt; a concurrent change or write failure fails only this installable."""
    try:
        _delete_receipt(ctx, key, receipt, token, holders)
    except (OSError, ValueError) as error:
        outcome.action = "failed"
        outcome.reasons.append(f"receipt was not removed: {error}")
        return False
    outcome.action = "retired"
    return True


def _dependencies(receipt: Mapping[str, Any], row: Mapping[str, object] | None) -> set[str] | None:
    """An installed receipt's dependency edges, or ``None`` when they cannot be determined.

    The installed generation's recorded edges always count, unioned with the effective identity's
    holder edges: every entry any applicable alias declares, whatever the merged verdict (a
    malformed or conflicting identity's readable edges still protect its providers). An applicable
    alias whose dependencies are unknown makes the whole set unknown.
    """
    recorded = receipt.get("dependencies")
    edges = {str(dependency) for dependency in recorded} if isinstance(recorded, list) else None
    if row is None:
        return edges
    current = effective.holder_edges(row)
    if current is None:
        return None
    return (edges or set()) | current


def _may_need(row: Mapping[str, object], key: str) -> bool:
    edges = effective.holder_edges(row)
    return edges is None or key in edges


def _holders(
    key: str, installed: Iterable[str], receipts: Mapping[str, Mapping[str, Any]],
    rows: Rows,
) -> list[str]:
    """Installed receipts that depend, or may depend, on ``key``."""
    holders = []
    for other in sorted(installed):
        dependencies = _dependencies(receipts[other], rows.get(other)) if other != key else set()
        if dependencies is None:
            holders.append(f"{other} (dependencies unknown)")
        elif key in dependencies:
            holders.append(other)
    return holders


def _owned_retire(
    ctx: si.Context, key: str, receipt: Mapping[str, Any], step: _Step, outcome: Outcome, holders: Holders, *,
    dry_run: bool, remove: Remove, timeout: float,
) -> None:
    """Retire under an owner-tokened claim re-checked against the latest receipts and records.

    The receipt snapshot is only a plan: an overlapping installation may have published a
    dependent or leased this receipt since, and another retirement may be removing it. The claim
    is created only when none is live and is held, without the receipt lock, until removal ends;
    only this run's token releases it. ``dry_run`` makes the same decision read-only.
    """
    from . import supplementary_ownership as ownership

    generation = receipt.get("generation")
    try:
        if dry_run:
            token, retained = None, ownership.preview(ctx, key, generation, holders)
        else:
            token, reason = ownership.claim(ctx, key, generation, holders, timeout)
            retained = reason if token is None else None
    except (OSError, ValueError, TimeoutError) as error:
        outcome.action = "failed"
        outcome.reasons.append(f"retirement could not be claimed; retained: {error}")
        return
    if retained is not None:
        outcome.action = "retain"
        outcome.reasons.append(retained)
        return
    if token is None:
        return
    try:
        _retire_one(ctx, key, receipt, step, outcome, remove=remove, timeout=timeout, token=token, holders=holders)
    finally:
        try:
            ownership.unclaim(ctx, key, token)
        except (OSError, ValueError, TimeoutError) as error:
            outcome.reasons.append(f"retirement claim expires on its own: {error}")


def retire(
    ctx: si.Context, harness: Path, repositories: Sequence[Path] = (), ids: Iterable[str] = (), *,
    dry_run: bool = False, timeout: float = 600.0, remove: Remove = default_remove,
    derive: si.Derive = roster.plan,
) -> tuple[int, dict[str, object]]:
    """Retire receipts whose registrations are authoritatively gone; never writes on ``dry_run``.

    Dependents retire before their providers; a provider stays while any installed receipt
    depends on it or its dependencies cannot be determined.
    """
    receipts = si.load_receipts(ctx)
    wanted = list(ids)
    unknown = [key for key in wanted if key not in receipts]
    if unknown:
        return si.EXIT_BLOCKED, {"error": f"no supplementary receipt: {', '.join(unknown)}", "installables": []}
    selected = {key: receipts[key] for key in (wanted or sorted(receipts))}
    try:
        result = derive(harness, repositories, platform=ctx.platform)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        rows = [
            Outcome(key, "retain", [f"roster could not be derived; retained: {error}"], str(receipt.get("name", "")))
            for key, receipt in selected.items()
        ]
        return si.EXIT_BLOCKED, {"dry_run": dry_run, "installables": [row.report() for row in rows]}
    by_id = effective_rows(result)
    installed = set(receipts)
    # An unnamed (unparsable) row of an installed plugin identity is that installation: its receipt holds.
    groups = {
        key: f"plugin:{owner[1]}@{owner[2]}"
        for key, owner in ((key, _owner(key)) for key in installed) if owner is not None and owner[0] == "plugin"
    }
    installed_groups = set(groups.values())
    # ... and its parsed edges are that installation's current ones when no alias names it.
    unnamed = {row.get("group"): row for row in by_id.values() if row.get("unnamed")}
    holder_rows: Rows = {
        **by_id, **{key: unnamed[group] for key, group in groups.items() if key not in by_id and group in unnamed},
    }
    outcomes: dict[str, Outcome] = {}
    waiting: list[str] = []
    for key, receipt in selected.items():
        outcome = outcomes[key] = Outcome(
            key, "retain", name=str(receipt.get("name", "")), generation=receipt.get("generation"),
        )
        retiring, reason = decide(key, receipt, result)
        outcome.reasons.append(reason)
        # A live registration that is not installed yet still needs its provider: any applicable
        # alias's edge counts, and one whose dependencies are unknown may need any provider.
        dependents = sorted(
            row_id for row_id, row in by_id.items()
            if row_id not in installed and not (row.get("unnamed") and row.get("group") in installed_groups)
            and row["state"] not in {*_RETIRED_STATES, "not-applicable"} and _may_need(row, key)
        )
        if retiring and dependents:
            retiring = False
            outcome.reasons.append(f"still required by {', '.join(dependents)}; retained")
        if retiring:
            waiting.append(key)
    progressed = True
    while progressed:
        progressed = False
        for key in list(waiting):
            if _holders(key, installed, receipts, holder_rows):
                continue
            waiting.remove(key)
            progressed = True
            outcome = outcomes[key]
            step = _plan_removal(ctx, key, receipts[key])
            outcome.reasons.extend(reason for reason in (step.reason, *step.notes) if reason)
            if step.action == "retain":
                continue
            outcome.action = "retire"
            # Only a dry run subtracts its simulated retirements; a real run re-reads the latest
            # receipts, where a dependent republished since this run retired it must still hold.
            gone = set(receipts) - installed if dry_run else set()

            def holding(fresh: Mapping[str, Mapping[str, Any]], key: str = key) -> list[str]:
                return _holders(key, set(fresh) - gone, fresh, holder_rows)

            _owned_retire(
                ctx, key, receipts[key], step, outcome, holding, dry_run=dry_run, remove=remove, timeout=timeout,
            )
            if outcome.action in {"retire", "retired"}:
                installed.discard(key)
    for key in waiting:
        holders = _holders(key, installed, receipts, holder_rows)
        outcomes[key].reasons.append(f"still installed: {', '.join(holders)}; retained")
    code = si.EXIT_FAILED if any(outcome.action == "failed" for outcome in outcomes.values()) else si.EXIT_OK
    return code, {"dry_run": dry_run, "installables": [outcome.report() for outcome in outcomes.values()]}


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

