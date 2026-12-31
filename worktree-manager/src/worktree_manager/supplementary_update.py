"""Opt-in supplementary convergence inside ``worktree-manager update``.

Discovery never authorizes installation. An operator enrolls the harness checkout (normally
the managed anchor the update fast-forwards) and any adopting repositories explicitly; only
then does an update, after its managed-anchor sync, derive the same composed selection as
``supplementary plan``, install each required installable independently and retire receipts
whose registration is authoritatively gone. Every outcome is per installable: one failure never
fails another installable or the first-party update.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
import copy
import json
import os
from pathlib import Path
import tempfile
from typing import Any, cast

from . import supplementary_documents as documents, supplementary_install as si
from . import supplementary_retire as sr
from . import supplementary_roster as roster

ENROLLMENT_SCHEMA = "worktree-manager.supplementary-enrollment"
Install = Callable[..., "tuple[int, dict[str, object]]"]
Retire = Callable[..., "tuple[int, dict[str, object]]"]
UPDATE_STEP_COMMAND = "_update-step"
UPDATE_STEP_ACTION = "supplementary-update-step"
UPDATE_STEP_TIMEOUT_S = 7200.0


def memoized(derive: si.Derive | None = None) -> si.Derive:
    """One source derivation per distinct reservation set for a whole convergence pass.

    The roster is a function of the (unchanging) source snapshot and the reservations; every
    installation-state input is still re-read per attempt by ``build_plan``.
    """
    cache: dict[tuple[object, ...], dict[str, object]] = {}

    def cached(
        harness: Path, repositories: Sequence[Path] = (), *, platform: str, first_party: Iterable[str] = (),
        reserved_names: Iterable[str] = (), reserved_commands: Iterable[str] = (),
    ) -> dict[str, object]:
        reservations = (tuple(first_party), tuple(reserved_names), tuple(reserved_commands))
        key = (str(harness), tuple(str(path) for path in repositories), platform, *reservations)
        if key not in cache:
            cache[key] = (derive or roster.plan)(
                harness, repositories, platform=platform, first_party=reservations[0],
                reserved_names=reservations[1], reserved_commands=reservations[2],
            )
        return copy.deepcopy(cache[key])

    return cached


def enrollment_path(ctx: si.Context) -> Path:
    return ctx.state_dir / "enrollment.json"


def load_enrollment(ctx: si.Context) -> tuple[Path, list[Path]] | None:
    """The enrolled ``(harness, repositories)``, or ``None`` when not enrolled."""
    try:
        document = documents.load_json(enrollment_path(ctx).read_bytes())
    except FileNotFoundError:
        return None
    if (
        not isinstance(document, dict) or document.get("schema") != ENROLLMENT_SCHEMA
        or document.get("version") != 1 or not isinstance(document.get("harness"), str)
        or not isinstance(document.get("repositories"), list)
        or not all(isinstance(path, str) for path in document["repositories"])
    ):
        raise ValueError(f"unsupported supplementary enrollment: {enrollment_path(ctx)}")
    return Path(document["harness"]), [Path(path) for path in document["repositories"]]


def enroll(ctx: si.Context, harness: Path, repositories: Sequence[Path]) -> dict[str, object]:
    for path in (harness, *repositories):
        if not path.is_dir():
            raise ValueError(f"not a directory: {path}")
    document = {
        "schema": ENROLLMENT_SCHEMA, "version": 1, "harness": str(harness.absolute()),
        "repositories": [str(path.absolute()) for path in repositories],
    }
    ctx.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".enrollment-", dir=ctx.state_dir)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(document, indent=2, sort_keys=True) + "\n")
        os.replace(temporary, enrollment_path(ctx))
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return {"enrolled": True, "harness": document["harness"], "repositories": document["repositories"]}


def unenroll(ctx: si.Context) -> dict[str, object]:
    """Stop update convergence; installed applications and receipts are untouched."""
    path = enrollment_path(ctx)
    existed = path.exists()
    path.unlink(missing_ok=True)
    return {"enrolled": False, "changed": existed}


def converge(
    ctx: si.Context, harness: Path, repositories: Sequence[Path] = (), *, dry_run: bool = False,
    install: Install = si.install, retire: Retire = sr.retire, derive: si.Derive | None = None,
) -> dict[str, object]:
    """Install each required installable on its own, then retire gone receipts; never raises."""
    outcomes: list[dict[str, object]] = []
    derive = derive or memoized()
    try:
        plan = si.build_plan(ctx, harness, repositories, derive=derive)
    except Exception as error:  # noqa: BLE001 - the first-party update must not fail here
        return {"state": "failed", "error": f"plan failed: {error}", "installables": outcomes}
    failed: set[str] = set()
    required = [key for key, item in plan.items.items() if item.state == "required"]
    for key in si._topological(required, plan.items):
        item = plan.items[key]
        outcome: dict[str, object] = {"id": key, "action": item.action}
        if item.unresolved:
            outcome["unresolved_sources"] = list(item.unresolved)
        outcomes.append(outcome)
        if item.action == "reused":
            outcome["result"] = "current"
            continue
        if item.action == "blocked":
            failed.add(key)
            outcome.update(result="blocked", reasons=list(item.reasons))
            continue
        broken = sorted(dependency for dependency in item.dependencies if dependency in failed)
        if broken:
            failed.add(key)
            outcome.update(result="skipped", reasons=[f"dependency {', '.join(broken)} did not install"])
            continue
        try:
            code, report = install(ctx, harness, repositories, [key], dry_run=dry_run, derive=derive)
        except Exception as error:  # noqa: BLE001 - isolate each installable
            code, report = si.EXIT_FAILED, {"error": str(error)}
        outcome["result"] = (
            "planned" if dry_run and code == si.EXIT_OK else str(report.get("result", "complete"))
            if code == si.EXIT_OK else "blocked" if code == si.EXIT_BLOCKED else "failed"
        )
        if code != si.EXIT_OK:
            failed.add(key)
            if "error" in report:
                outcome["reasons"] = [str(report["error"])]
    for key, item in plan.items.items():
        if item.state != "required" and item.action == "blocked":
            outcomes.append({
                "id": key, "action": "blocked", "result": "blocked", "reasons": list(item.reasons),
                **({"unresolved_sources": list(item.unresolved)} if item.unresolved else {}),
            })
    try:
        retire_code, retired = retire(ctx, harness, repositories, dry_run=dry_run, derive=derive)
        retirement: object = retired.get("installables", [])
    except Exception as error:  # noqa: BLE001
        retire_code, retirement = si.EXIT_FAILED, {"error": str(error)}
    # Diagnostics only: the caller decides whether this affects any exit code.
    settled = (
        plan.complete and retire_code == si.EXIT_OK
        and not any(row["result"] in {"blocked", "failed", "skipped"} for row in outcomes)
    )
    return {
        "state": "ok" if settled else "partial", "complete": plan.complete, "unresolved": plan.unresolved,
        "installables": outcomes, "retirement": retirement, "retirement_exit": retire_code,
    }


def exit_code(report: Mapping[str, object]) -> int:
    """0 when settled; 1 when anything failed; otherwise 3 (blocked, incomplete or retained)."""
    if report.get("state") == "ok":
        return si.EXIT_OK
    rows = cast("list[dict[str, object]]", report.get("installables", []))
    failed = (
        "error" in report or report.get("retirement_exit") == si.EXIT_FAILED
        or isinstance(report.get("retirement"), dict) or any(row.get("result") == "failed" for row in rows)
    )
    return si.EXIT_FAILED if failed else si.EXIT_BLOCKED


def run_update_step(
    say: Callable[[str], None], *, context: si.Context | None = None,
    install: Install = si.install, retire: Retire = sr.retire,
) -> dict[str, object]:
    """The update's supplementary phase; silent unless enrolled, and never fails the update."""
    ctx = context or si.Context.for_home(Path.home())
    try:
        enrolled = load_enrollment(ctx)
    except (OSError, ValueError) as error:
        say(f"supplementary: enrollment unreadable, skipped ({error})")
        return {"state": "failed", "error": str(error)}
    if enrolled is None:
        return {"state": "not-enrolled"}
    harness, repositories = enrolled
    if not harness.is_dir() or not all(path.is_dir() for path in repositories):
        say("supplementary: an enrolled checkout is unavailable; installations retained")
        return {"state": "unavailable"}
    say("Converging enrolled supplementary installables")
    report = converge(ctx, harness, repositories, install=install, retire=retire)
    if report.get("complete") is False:
        say(f"supplementary: roster is incomplete ({', '.join(cast('list[str]', report.get('unresolved', [])))})")
    for row in cast("list[dict[str, object]]", report.get("installables", [])):
        reasons = cast("list[str]", row.get("reasons", []))
        say(f"supplementary: {row['id']}: {row.get('result')}" + (f" ({'; '.join(reasons)})" if reasons else ""))
    retirement = report.get("retirement")
    if isinstance(retirement, list):
        for entry in cast("list[Mapping[str, Any]]", retirement):
            notes = [str(reason) for reason in entry.get("reasons", [])]
            # Retaining a still-registered installable is the ordinary case; report the rest.
            if entry.get("action") != "retain" or not (notes and notes[0].startswith("registration is ")):
                say(f"supplementary: {entry['id']}: {entry['action']} ({'; '.join(notes)})")
    elif isinstance(retirement, dict):
        say(f"supplementary retirement failed: {retirement.get('error')}")
    if "error" in report:
        say(f"supplementary: {report['error']}")
    return report


def delegate_update_step(
    root: Path, version: str, environment: dict[str, str] | None, say: Callable[[str], None], *,
    context: si.Context | None = None, timeout: float = UPDATE_STEP_TIMEOUT_S,
) -> str:
    """Run the update step in the selected Manager slot; ``"unsupported"`` allows a local fallback."""
    from . import update_orchestration

    try:
        if load_enrollment(context or si.Context.for_home(Path.home())) is None:
            return "not-enrolled"
    except (OSError, ValueError):
        return "unsupported"  # the local step reports the unreadable enrollment
    return update_orchestration.run_updated_manager_step(
        root, version, environment, say, subcommand=["supplementary", UPDATE_STEP_COMMAND],
        action=UPDATE_STEP_ACTION, label="supplementary convergence",
        consequence="installations retained; convergence resumes on the next update", timeout=timeout,
    )


def update_step_payload(ctx: si.Context) -> dict[str, object]:
    """The selected Manager's side of ``delegate_update_step``: one JSON completion line."""
    messages: list[str] = []
    report = run_update_step(messages.append, context=ctx)
    return {"action": UPDATE_STEP_ACTION, "ok": True, "messages": messages, "state": report.get("state")}


def add_parsers(commands: Any, sources: Callable[..., None]) -> None:
    enrolling = commands.add_parser(
        "enroll", allow_abbrev=False, help="opt this source selection into `worktree-manager update`",
    )
    sources(enrolling, required=True)
    commands.add_parser("unenroll", allow_abbrev=False, help="stop update convergence (keeps installations)")
    converging = commands.add_parser(
        "converge", allow_abbrev=False, help="run the update's per-installable install and retire step",
    )
    converging.add_argument("--dry-run", "-n", action="store_true")
    commands.add_parser(UPDATE_STEP_COMMAND, allow_abbrev=False)


def run(args: Any, ctx: si.Context) -> tuple[int, dict[str, object]]:
    if args.command == "enroll":
        return si.EXIT_OK, enroll(ctx, args.harness, args.repository)
    if args.command == "unenroll":
        return si.EXIT_OK, unenroll(ctx)
    enrolled = load_enrollment(ctx)
    if enrolled is None:
        return si.EXIT_BLOCKED, {"error": "not enrolled; run `worktree-manager supplementary enroll --harness <checkout>`"}
    report = converge(ctx, *enrolled, dry_run=args.dry_run)
    return exit_code(report), report
