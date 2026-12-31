"""Effective identities: alias x platform x state combinations resolve independently of order and of
rows excluded on this host, and every consumer (plan, install inputs, retire) reads the same identity."""
from __future__ import annotations

import copy
from itertools import combinations_with_replacement, permutations
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from test_supplementary_install import ready, write

from worktree_manager import supplementary_install as supplementary, supplementary_retire as retirement
from worktree_manager import supplementary_roster as roster

REPO = "owner/adopter"
X = f"plugin:x@{REPO}/x"
Y = f"plugin:y@{REPO}/y"
D = f"plugin:d@{REPO}/d"
Z = f"plugin:z@{REPO}/z"
PLATFORMS = {"this": ["linux"], "other": ["windows"], "all": ["linux", "windows"]}
# (state, platform): a parsed enabled, disabled or malformed alias, or an enabled unreadable one.
VARIANTS = [(state, where) for state in ("enabled", "disabled", "malformed") for where in PLATFORMS] + [("unavailable", "")]

Variant = tuple[str, str]


def _source(marketplace: str, plugin: str, commit: str) -> dict[str, object]:
    return {
        "repository": REPO, "ref": "main", "commit": commit, "marketplace": marketplace, "plugin": plugin,
        "registration": f"plugins/{plugin}/scripts/service.yaml",
    }


def _outcome(state: str, commit: str) -> dict[str, object]:
    return {"state": state, "repository": REPO, "ref": "main", "commit": commit, "installables": 1}


def members(
    aliases: list[tuple[int, Variant]], *, shared: bool, deps: bool,
) -> tuple[list[dict[str, object]], dict[str, dict[str, object]]]:
    """Registration rows and selection outcomes for aliases ``x@m<i>`` plus a healthy peer ``y``."""
    rows: list[dict[str, object]] = []
    outcomes: dict[str, dict[str, object]] = {}
    for index, (state, where) in aliases:
        key, commit = f"x@m{index}", f"c{index}"
        if state == "unavailable":
            outcomes[key] = {"state": "source-unavailable", "repository": REPO, "error": "unreadable"}
            continue
        row: dict[str, object] = {
            "id": X, "state": {"enabled": "candidate"}.get(state, state), "source": _source(f"m{index}", "x", commit),
            "name": "x", "project": "x", "project_path": "plugins/x/app",
            "commands": ["x", *(["shared"] if shared else [])], "dependencies": [D] if deps else [],
            "platforms": PLATFORMS[where],
        }
        if state == "malformed":
            # A field failed validation: the selection key is its fallback id, every parsed field kept.
            row.update(id=key, unnamed=True, error="project version is not static")
        rows.append(row)
        outcomes[key] = _outcome("disabled" if state == "disabled" else "enabled", commit)
    rows.append({
        "id": Y, "state": "candidate", "source": _source("mp", "y", "cp"), "name": "y", "project": "y",
        "project_path": "plugins/y/app", "commands": ["y", *(["shared"] if shared else [])], "dependencies": [],
    })
    outcomes["y@mp"] = _outcome("enabled", "cp")
    if deps:
        rows.append({
            "id": D, "state": "disabled", "source": _source("md", "d", "cd"), "name": "d", "project": "d",
            "project_path": "plugins/d/app", "commands": ["d"], "dependencies": [],
        })
        outcomes["d@md"] = _outcome("disabled", "cd")
    return rows, outcomes


class Host:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.harness = tmp_path / "harness"
        self.harness.mkdir()
        self.ctx = supplementary.Context.for_home(tmp_path / "home", "linux")
        write(tmp_path / "home" / ".copilot-extensions" / "install-footprint", "new\n")
        self.current: tuple[list[dict[str, object]], dict[str, dict[str, object]]] = ([], {})
        # Installed generations by name: a warm path needs a selected declaration, launchers and
        # (for reuse) a matching receipt.
        self.installed: dict[str, tuple[str, dict[str, Any]]] = {}
        monkeypatch.setattr(supplementary, "selected_declaration", lambda _ctx, name: self.installed.get(name))
        monkeypatch.setattr(supplementary, "launcher_for", lambda _ctx, _command: self.harness)
        monkeypatch.setattr(roster, "_directory", lambda path: path)
        monkeypatch.setattr(roster, "_plugin_rows", lambda _harness, _cache: copy.deepcopy(self.current))
        monkeypatch.setattr(roster, "_repository_rows", lambda _repositories, _cache: ([], {}))

    def plan(
        self, rows: list[dict[str, object]], outcomes: dict[str, dict[str, object]], receipts: dict[str, Any] | None = None,
    ) -> supplementary.Plan:
        self.current = (rows, outcomes)
        if receipts is not None:
            write(self.ctx.receipts_path, {"schema": supplementary.RECEIPTS_SCHEMA, "version": 1, "receipts": receipts})
        return supplementary.build_plan(self.ctx, self.harness, qualify=ready)

    def install(
        self, rows: list[dict[str, object]], outcomes: dict[str, dict[str, object]], receipts: dict[str, Any],
    ) -> tuple[int, dict[str, object]]:
        """A bare dry-run install over ``receipts``."""
        self.current = (rows, outcomes)
        write(self.ctx.receipts_path, {"schema": supplementary.RECEIPTS_SCHEMA, "version": 1, "receipts": receipts})
        return supplementary.install(self.ctx, self.harness, dry_run=True, qualify=ready)

    def put(self, name: str, commands: list[str], commit: str) -> None:
        self.installed[name] = ("g1", {
            "name": name, "commands": commands,
            "construction": {"identity": {"runtime_source": {"source_commit": commit}}},
        })

    def retire(
        self, rows: list[dict[str, object]], outcomes: dict[str, dict[str, object]], receipts: dict[str, Any],
    ) -> dict[str, str]:
        self.current = (rows, outcomes)
        write(self.ctx.receipts_path, {"schema": supplementary.RECEIPTS_SCHEMA, "version": 1, "receipts": receipts})
        _code, report = retirement.retire(self.ctx, self.harness, dry_run=True)
        return {str(row["id"]): str(row["action"]) for row in cast("list[dict[str, object]]", report["installables"])}


def receipt(
    name: str, commit: str, dependencies: list[str], *, repository: str = REPO, registration: str = "r",
) -> dict[str, object]:
    return {
        "name": name, "source": {"repository": repository, "ref": "main", "commit": commit, "registration": registration},
        "generation": "g1", "commands": [name], "dependencies": dependencies,
    }


def _plugin(name: str, commit: str, dependencies: list[str]) -> dict[str, object]:
    """An enabled, healthy registration of plugin ``name`` from marketplace ``m<name>``."""
    return {
        "id": f"plugin:{name}@{REPO}/{name}", "state": "candidate", "source": _source(f"m{name}", name, commit),
        "name": name, "project": name, "project_path": f"plugins/{name}/app", "commands": [name],
        "dependencies": dependencies,
    }


def _reuse(host: Host, receipts: dict[str, Any], row: Mapping[str, object]) -> None:
    """Make ``row``'s registration installed and qualified for reuse (a receipt and its generation)."""
    source = cast("dict[str, str]", row["source"])
    host.put(str(row["name"]), cast("list[str]", row["commands"]), source["commit"])
    receipts[str(row["id"])] = receipt(
        str(row["name"]), source["commit"], cast("list[str]", row.get("dependencies", [])),
        registration=source["registration"],
    )


REFUSED = "refused"


def _bare(host: Host, rows: list[dict[str, object]], outcomes: dict[str, dict[str, object]], receipts: dict[str, Any]) -> str:
    """A bare dry-run install's verdict: ``ok``, ``partial`` or ``refused`` (nothing installed)."""
    code, report = host.install(rows, outcomes, receipts)
    if code == supplementary.EXIT_OK:
        return "ok"
    return "partial" if report.get("result") == "partial" else REFUSED


def outcome(plan: supplementary.Plan) -> dict[str, tuple[object, ...]]:
    """What a consumer sees; an identity excluded on this host is the same as an absent one."""
    return {
        key: (item.state, item.action, tuple(sorted(item.source.items())), item.commands, item.dependencies,
              tuple(item.reasons))
        for key, item in plan.items.items() if item.state != "not-applicable"
    }


def applicable(variant: Variant) -> bool:
    return variant[0] == "unavailable" or variant[1] in {"this", "all"}


def scenarios() -> list[tuple[Variant, ...]]:
    return [*combinations_with_replacement(VARIANTS, 2), *combinations_with_replacement(VARIANTS, 3)]


def test_effective_identity_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host = Host(tmp_path, monkeypatch)
    failures: dict[str, list[str]] = {}

    def fail(invariant: str, case: object) -> None:
        failures.setdefault(invariant, []).append(repr(case))

    for combination in scenarios():
        for shared in (False, True):
            aliases = list(enumerate(combination))
            baseline = outcome(host.plan(*members(aliases, shared=shared, deps=False)))
            case = (combination, shared)
            # (a) alias order never matters.
            for order in permutations(aliases):
                if outcome(host.plan(*members(list(order), shared=shared, deps=False))) != baseline:
                    fail("a", case)
                    break
            # (b) rows for another platform change nothing versus removing them.
            kept = [(index, variant) for index, variant in aliases if applicable(variant)]
            if outcome(host.plan(*members(kept, shared=shared, deps=False))) != baseline:
                fail("b", case)
            # (c) the healthy peer is blocked only by an applicable row claiming its command.
            claimed = shared and any(applicable(v) and v[0] != "unavailable" for v in combination)
            plan = host.plan(*members(aliases, shared=shared, deps=False))
            if (plan.items[Y].action == "blocked") != claimed or plan.items[Y].action not in {"blocked", "install"}:
                fail("c", case)
            # (d) install inputs always come from one applicable, enabled alias.
            for item in plan.items.values():
                if item.action != "install" or item.id == Y:
                    continue
                index = int(item.source.get("marketplace", "m-1")[1:])
                variant = combination[index] if 0 <= index < len(combination) else ("", "")
                if variant[0] != "enabled" or not applicable(variant) or item.commands != (
                    "x", *(("shared",) if shared else ())
                ):
                    fail("d", case)
    for combination in scenarios():
        aliases = list(enumerate(combination))
        # Parsed aliases applicable here; an unreadable source's dependencies are unknown, and
        # retirement is owner-scoped, so it holds no provider by itself.
        parsed = [v for v in combination if v[0] != "unavailable" and applicable(v)]
        for installed in (None, [], [D]):
            receipts: dict[str, Any] = {D: receipt("d", "cd", [])}
            if installed is not None:
                receipts[X] = receipt("x", "c0", installed)
            actions = host.retire(*members(aliases, shared=False, deps=True), receipts)
            scenario = (combination, installed)
            # (e) a provider stays while an applicable, not disabled alias declares it, or while an
            # installed dependent stays whose receipt or applicable aliases declare it.
            needed = any(v[0] != "disabled" for v in parsed) or (
                installed is not None and actions[X] != "retire" and (bool(installed) or bool(parsed))
            )
            if actions[D] == "retire" and needed:
                fail("e", scenario)
            for order in permutations(aliases):
                if host.retire(*members(list(order), shared=False, deps=True), receipts) != actions:
                    fail("a", scenario)
                    break
            kept = [(index, variant) for index, variant in aliases if applicable(variant)]
            if host.retire(*members(kept, shared=False, deps=True), receipts) != actions:
                fail("b", scenario)
    summary = {key: (len(cases), cases[:3]) for key, cases in sorted(failures.items())}
    assert not failures, json.dumps(summary, indent=1)


def test_install_inputs_come_from_the_applicable_alias_whatever_the_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Windows-only alias listed first never supplies source, commands or dependencies on Linux.
    host = Host(tmp_path, monkeypatch)
    rows, outcomes = members([(0, ("enabled", "other")), (1, ("enabled", "this"))], shared=False, deps=False)
    cast("list[str]", rows[0]["commands"]).append("windows-only")
    rows[0]["dependencies"] = [D]
    item = host.plan(rows, outcomes).items[X]
    assert item.state == "required" and item.action == "install"
    assert item.source["marketplace"] == "m1" and item.commands == ("x",) and item.dependencies == ()


def test_an_excluded_disabled_alias_never_conflicts_with_the_applicable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    host = Host(tmp_path, monkeypatch)
    plan = host.plan(*members([(0, ("disabled", "other")), (1, ("enabled", "this"))], shared=False, deps=False))
    assert plan.items[X].state == "required" and plan.items[X].action == "install"
    assert plan.items[X].source["marketplace"] == "m1" and plan.items[Y].action == "install"


def test_partly_invalid_dependencies_still_hold_their_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # beta's installed generation recorded no dependencies; its current declaration [alpha, 1] is
    # malformed, but the readable alpha entry still holds disabled alpha in both holder checks.
    host = Host(tmp_path, monkeypatch)
    rows, outcomes = members([(0, ("malformed", "this"))], shared=False, deps=False)
    rows[0].pop("dependencies")
    rows[0]["dependency_hints"] = [D]
    rows.append({
        "id": D, "state": "disabled", "source": _source("md", "d", "cd"), "name": "d", "project": "d",
        "project_path": "plugins/d/app", "commands": ["d"], "dependencies": [],
    })
    outcomes["d@md"] = _outcome("disabled", "cd")
    rows[0].update(id=X, unnamed=False)
    for receipts in ({D: receipt("d", "cd", [])}, {D: receipt("d", "cd", []), X: receipt("x", "c0", [])}):
        assert host.retire(rows, outcomes, receipts)[D] == "retain"
    # A declaration whose dependencies are not even a list may need any provider.
    rows[0].pop("dependency_hints")
    assert host.retire(rows, outcomes, {D: receipt("d", "cd", []), X: receipt("x", "c0", [])})[D] == "retain"


def test_a_reused_dependent_never_readmits_a_blocked_provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # beta is installed and unchanged, but its provider alpha is now blocked by another owner's
    # retained receipt. Reuse must not pull alpha back into a bare install's closure (which would
    # refuse everything): beta is deferred with alpha, and unrelated gamma still installs.
    host = Host(tmp_path, monkeypatch)
    alpha, beta, gamma = _plugin("alpha", "ca", []), _plugin("beta", "cb", [f"plugin:alpha@{REPO}/alpha"]), _plugin("gamma", "cg", [])
    rows = [alpha, beta, gamma]
    outcomes = {f"{name}@m{name}": _outcome("enabled", commit) for name, commit in (("alpha", "ca"), ("beta", "cb"), ("gamma", "cg"))}
    receipts: dict[str, Any] = {"plugin:alpha@owner/other/alpha": receipt("alpha", "co", [], repository="owner/other")}
    _reuse(host, receipts, beta)
    plan = host.plan(rows, outcomes, receipts)
    assert plan.items[str(alpha["id"])].action == "blocked"
    assert plan.items[str(beta["id"])].action == "blocked"
    assert f"dependency {alpha['id']} is blocked" in plan.items[str(beta["id"])].reasons
    assert plan.items[str(gamma["id"])].action == "install"
    code, report = host.install(rows, outcomes, receipts)
    assert code == supplementary.EXIT_BLOCKED and report.get("result") == "partial", report
    planned = {str(row["id"]): str(row["action"]) for row in cast("list[dict[str, object]]", report["installables"])}
    assert planned[str(gamma["id"])] == "install" and planned[str(beta["id"])] == "blocked"


WARM = ("reused", "recover")


def test_warm_paths_keep_the_effective_identity_invariants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """(c) and blocking over warm paths: x's aliases as before, the peer y installed (reused or
    recoverable), z installed and depending on x, and optionally another owner's receipt for x."""
    host = Host(tmp_path, monkeypatch)
    failures: dict[str, list[str]] = {}
    z = _plugin("z", "cz", [X])
    for combination in scenarios():
        for warm in WARM:
            for foreign in (False, True):
                for shared in (False, True):
                    case = repr((combination, warm, foreign, shared))
                    host.installed.clear()
                    rows, outcomes = members(list(enumerate(combination)), shared=shared, deps=False)
                    rows.append(copy.deepcopy(z))
                    outcomes["z@mz"] = _outcome("enabled", "cz")
                    receipts: dict[str, Any] = {}
                    if foreign:
                        receipts["plugin:x@owner/other/x"] = receipt("x", "co", [], repository="owner/other")
                    _reuse(host, receipts, rows[-1])
                    peer = next(row for row in rows if row["id"] == Y)
                    cold = host.plan(rows, outcomes, receipts).items
                    warmed: list[dict[str, object]] = [peer]
                    if X in cold:
                        warmed.append({"id": X, "name": "x", "commands": list(cold[X].commands), "source": cold[X].source})
                    for row in warmed:
                        if warm == "reused":
                            _reuse(host, receipts, row)
                        else:
                            source = cast("dict[str, str]", row["source"])
                            host.put(str(row["name"]), cast("list[str]", row["commands"]), source["commit"])
                    items = host.plan(rows, outcomes, receipts).items
                    claimed = shared and any(applicable(v) and v[0] != "unavailable" for v in combination)
                    # (c) the unrelated peer is blocked only by an applicable claimant, warm or cold.
                    if (items[Y].action == "blocked") != claimed or (not claimed and items[Y].action != warm):
                        failures.setdefault("c", []).append(case)
                    # A dependent is never reused, recovered or installed over a blocked provider.
                    usable = {"reused", "recover", "install"}
                    if items[Z].action in usable and (X not in items or items[X].action not in usable):
                        failures.setdefault("closure", []).append(case)
                    # A bare install never refuses: blocked rows are deferred, the rest proceed.
                    if _bare(host, rows, outcomes, receipts) == REFUSED:
                        failures.setdefault("refused", []).append(case)
    summary = {key: (len(cases), cases[:3]) for key, cases in sorted(failures.items())}
    assert not failures, json.dumps(summary, indent=1)
