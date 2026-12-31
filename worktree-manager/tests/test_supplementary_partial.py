"""An unavailable or malformed source blocks only the installables whose closure touches it."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
from typing import cast

import pytest
from test_supplementary_install import ALPHA, BETA, GAMMA, TOOL, Fixture, actions, commit, git, reasons, ready, tool, write

from worktree_manager import supplementary_install as supplementary

LATE = "plugin:late@owner/late/late"


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    """The adopter fixture plus an enabled plugin whose local marketplace is not yet available."""
    fixture = Fixture(tmp_path)
    fixture.opt_in()
    settings_path = fixture.harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["late-local"] = {
        "source": {"source": "directory", "path": str(tmp_path / "late")},
    }
    settings["enabledPlugins"]["late@late-local"] = True
    write(settings_path, settings)
    return fixture


def publish_late(fx: Fixture, *commands: str) -> None:
    """Make the unavailable source available, registering ``late`` with ``commands``."""
    late = fx.source.parent / "late"
    git(fx.source.parent, "init", "-q", str(late))
    git(late, "remote", "add", "origin", "https://example.invalid/owner/late.git")
    write(late / ".github/plugin/marketplace.json", {"name": "late-local", "plugins": [{"name": "late", "source": "./plugins/late"}]})
    write(late / "plugins/late/plugin.json", {"name": "late"})
    write(late / "plugins/late/scripts/service.yaml", (
        "name: late\ntype: tool\nextensions:\n  installable:\n    version: 1\n    project: late\n"
        f"    commands: [{', '.join(('late', *commands))}]\n"
    ))
    write(late / "plugins/late/app/pyproject.toml", '[project]\nname = "late"\nversion = "1.0"\n[project.scripts]\n' + "".join(
        f'{command} = "x:main"\n' for command in ("late", *commands)
    ))
    write(late / "pyproject.toml", '[tool.copilot-extensions.python-projects]\nlate = "plugins/late/app"\n')
    commit(late)


def test_an_unrelated_unavailable_source_does_not_block_complete_installables(fx: Fixture) -> None:
    tool(fx.source, "plugins/gamma", "gamma", deps=LATE)
    commit(fx.source)
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.complete is False and plan.unresolved == ["late@late-local"]
    assert plan.items[ALPHA].action == "install" and plan.items[BETA].action == "install"
    assert plan.items[GAMMA].action == "blocked"
    assert "dependency closure touches unresolved source late@late-local" in plan.items[GAMMA].reasons
    assert supplementary.main(["plan", "--harness", str(fx.harness)], context=fx.ctx) == supplementary.EXIT_BLOCKED

    # An explicit request for a complete closure installs and succeeds.
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and "partial" not in str(report.get("result"))
    # An explicit request touching the unresolved source still refuses, naming it.
    code, report = fx.install(GAMMA)
    assert code == supplementary.EXIT_BLOCKED
    assert any("late@late-local" in reason for reason in reasons(report, GAMMA))
    # A bare install converges every complete installable, then reports the rest as partial.
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED and report["result"] == "partial"
    assert actions(report) == {ALPHA: "reused", BETA: "install", GAMMA: "blocked"}
    assert report["unresolved"] == ["late@late-local"]
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}


# The per-row fields documented for `plan --json` and `install --json` (README, "Supplementary
# installables"); `generation` accompanies `reused`/`recover`, `error` a roster-reported error.
ROW_FIELDS = {
    "id", "name", "state", "action", "source", "project", "commands", "dependencies", "steps", "reasons",
    "unresolved_sources",
}


def test_plan_json_emits_every_documented_row_field(fx: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    tool(fx.source, "plugins/gamma", "gamma", deps=LATE)
    # delta's registration is malformed (unsupported version), so its row carries the roster error.
    names = ["alpha", "beta", "gamma", "delta"]
    write(fx.source / ".github/plugin/marketplace.json", {
        "name": "adopter-local", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in names],
    })
    write(fx.source / "plugins/delta/plugin.json", {"name": "delta"})
    write(fx.source / "plugins/delta/scripts/service.yaml", TOOL.format(
        name="delta", project="delta", commands="delta", dependencies="",
    ).replace("version: 1", "version: 9"))
    commit(fx.source)
    settings_path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["enabledPlugins"]["delta@adopter-local"] = True
    write(settings_path, settings)
    fx.put_installed("alpha", fx.declaration("alpha"))
    assert supplementary.main(["plan", "--harness", str(fx.harness), "--json"], context=fx.ctx) == supplementary.EXIT_BLOCKED
    report = json.loads(capsys.readouterr().out)
    assert report["complete"] is False and report["unresolved"] == ["delta@adopter-local", "late@late-local"]
    rows = {row["id"]: row for row in report["installables"]}
    for row in rows.values():
        assert ROW_FIELDS <= set(row), sorted(ROW_FIELDS - set(row))
    source = {"repository": "owner/adopter", "ref": "refs/remotes/origin/main", "commit": fx.commit}
    gamma = rows[GAMMA]
    assert gamma["unresolved_sources"] == ["late@late-local"]
    assert {k: gamma[k] for k in ("name", "state", "action", "project", "commands", "dependencies", "steps")} == {
        "name": "gamma", "state": "missing-dependency", "action": "blocked", "project": "gamma",
        "commands": ["gamma"], "dependencies": [LATE], "steps": [],
    }
    assert "dependency closure touches unresolved source late@late-local" in gamma["reasons"]
    delta = rows["delta@adopter-local"]  # a malformed registration keeps its selection id
    assert (delta["state"], delta["action"], delta["name"], delta["commands"]) == ("malformed", "blocked", "delta", ["delta"])
    assert "version" in delta["error"] and delta["error"] in " ".join(delta["reasons"])
    assert source.items() <= gamma["source"].items()
    assert gamma["source"]["registration"] == "plugins/gamma/scripts/service.yaml"
    beta = rows[BETA]
    assert (beta["action"], beta["dependencies"], beta["unresolved_sources"], beta["reasons"]) == ("install", [ALPHA], [], [])
    assert beta["steps"] and "generation" not in beta and "error" not in beta
    # The CLI qualifies alpha with real readiness; the same serialized report with the installed
    # generation qualified carries `generation` on the recoverable row.
    assert rows[ALPHA]["action"] == "install" and "generation" not in rows[ALPHA]
    warm = json.loads(json.dumps(supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).report()))
    (alpha,) = [row for row in warm["installables"] if row["id"] == ALPHA]
    assert ROW_FIELDS <= set(alpha)
    assert (alpha["action"], alpha["generation"], alpha["steps"]) == ("recover", "1.0", ["recover-receipt"])


def test_converge_rows_name_their_unresolved_sources(fx: Fixture) -> None:
    from worktree_manager import supplementary_update as update

    tool(fx.source, "plugins/gamma", "gamma", deps=LATE)
    commit(fx.source)
    report = update.converge(fx.ctx, fx.harness, dry_run=True, install=lambda *a, **k: (0, {}), retire=lambda *a, **k: (0, {}))
    rows = {row["id"]: row for row in cast("list[dict[str, object]]", report["installables"])}
    assert rows[GAMMA]["unresolved_sources"] == ["late@late-local"] and rows[GAMMA]["result"] == "blocked"
    assert "unresolved_sources" not in rows[ALPHA]


def test_which_names_why_a_registered_command_cannot_be_installed(fx: Fixture) -> None:
    tool(fx.source, "plugins/gamma", "gamma", deps=LATE)
    commit(fx.source)
    code, message = supplementary.which(fx.ctx, "gamma", fx.harness)
    assert code == supplementary.EXIT_FAILED and "cannot be installed" in message
    assert "missing-dependency" in message and "late@late-local" in message and "install gamma" not in message
    code, message = supplementary.which(fx.ctx, "late", fx.harness)
    assert code == supplementary.EXIT_FAILED and "unresolved sources may provide it: late@late-local" in message
    code, message = supplementary.which(fx.ctx, "alpha", fx.harness)
    assert code == supplementary.EXIT_FAILED and f"install {ALPHA}" in message


def test_a_source_that_later_claims_an_installed_command_conflicts_and_never_re_owns_it(fx: Fixture) -> None:
    code, _report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK
    launcher = supplementary.launcher_for(fx.ctx, "alpha")
    assert launcher is not None
    publish_late(fx, "alpha")
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.complete is True
    late = plan.items[LATE]
    assert late.state == "conflict" and late.action == "blocked" and "conflict" in late.reasons
    assert "reserved command:alpha" in late.reasons
    code, report = fx.install(LATE)
    assert code == supplementary.EXIT_BLOCKED and actions(report)[LATE] == "blocked"
    receipts = supplementary.load_receipts(fx.ctx)
    assert set(receipts) == {ALPHA} and receipts[ALPHA]["commands"] == ["alpha"]
    assert supplementary.which(fx.ctx, "alpha") == (supplementary.EXIT_OK, str(launcher))
    assert not (fx.ctx.apps_root / "late").exists()


def test_which_counts_installed_first_party_providers_like_planning(fx: Fixture) -> None:
    tool(fx.source, "plugins/gamma", "gamma", deps="first-party:agent-vault")
    commit(fx.source)
    code, message = supplementary.which(fx.ctx, "gamma", fx.harness)
    assert code == supplementary.EXIT_FAILED and "first-party:agent-vault is not installed" in message
    fx.put_installed("agent-vault", {"name": "agent-vault", "commands": ["agent-vault"]})
    code, message = supplementary.which(fx.ctx, "gamma", fx.harness)
    assert code == supplementary.EXIT_FAILED and f"install {GAMMA}" in message


def test_which_never_suggests_installing_a_reserved_command(fx: Fixture) -> None:
    write(fx.source / "plugins/gamma/scripts/service.yaml", TOOL.format(
        name="agent-vault", project="gamma", commands="agent-vault", dependencies="",
    ))
    write(fx.source / "plugins/gamma/app/pyproject.toml", '[project]\nname = "gamma"\nversion = "1.0"\n[project.scripts]\nagent-vault = "x:main"\n')
    commit(fx.source)
    code, message = supplementary.which(fx.ctx, "agent-vault", fx.harness)
    assert code == supplementary.EXIT_FAILED and "cannot be installed" in message
    assert "reserved command:agent-vault" in message and "supplementary install" not in message


def test_which_attributes_a_command_whose_project_fails_validation(fx: Fixture) -> None:
    write(fx.source / "plugins/alpha/app/pyproject.toml", '[project]\nname = "alpha"\n[project.scripts]\nalpha = "x:main"\n')
    commit(fx.source)
    code, message = supplementary.which(fx.ctx, "alpha", fx.harness)
    assert code == supplementary.EXIT_FAILED and "alpha is registered by alpha@adopter-local but cannot be installed" in message
    assert "static [project].version" in message and "unresolved sources" not in message

def alias(fx: Fixture, catalog: list[str], selections: dict[str, bool]) -> None:
    """A second marketplace inside the adopter repository listing copies of ``catalog``'s plugins."""
    root = fx.source / "alias"
    for name in catalog:
        shutil.copytree(fx.source / "plugins" / name, root / "plugins" / name)
    write(root / ".github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in catalog],
    })
    commit(fx.source)
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(root)}}
    settings["enabledPlugins"].update(selections)
    write(path, settings)


def test_a_disabled_alias_never_hides_a_malformed_selection_from_a_bare_install(fx: Fixture) -> None:
    # The enabled alias copy of alpha is malformed (its project lies outside the plugin); the
    # disabled selection of the healthy alpha shares its qualified id. beta's missing dependency is
    # attributed to the malformed selection, so the bare install still converges unrelated gamma.
    tool(fx.source, "plugins/gamma", "gamma")
    alias(fx, ["alpha"], {"alpha@adopter-alias": True, "alpha@adopter-local": False})
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.deferred(BETA) and "alpha@adopter-alias" in plan.items[BETA].unresolved
    assert plan.items[GAMMA].action == "install"
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED and report["result"] == "partial"
    assert actions(report)[GAMMA] == "install" and actions(report)[BETA] == "blocked"
    assert set(supplementary.load_receipts(fx.ctx)) == {GAMMA}
    code, message = supplementary.which(fx.ctx, "beta", fx.harness)
    assert code == supplementary.EXIT_FAILED and "cannot be installed" in message and "alpha@adopter-alias" in message


def test_an_unreadable_alias_of_a_known_identity_makes_it_malformed_not_installable(fx: Fixture) -> None:
    # The alias catalog does not list alpha, so that enabled selection is unavailable at a known
    # repository: alpha's identity is ambiguous and deferred, and never offered for install.
    tool(fx.source, "plugins/gamma", "gamma")
    alias(fx, [], {"alpha@adopter-alias": True})
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.items[ALPHA].state == "malformed" and plan.deferred(ALPHA) and plan.deferred(BETA)
    assert "registered by 2 selections" in str(plan.items[ALPHA].error)
    assert plan.items[GAMMA].action == "install"
    code, message = supplementary.which(fx.ctx, "alpha", fx.harness)
    assert code == supplementary.EXIT_FAILED and "cannot be installed" in message and "malformed" in message
    assert "supplementary install" not in message


def test_a_command_shared_with_conflicted_aliases_blocks_a_third_registration(fx: Fixture) -> None:
    # Two aliases of alpha conflict with each other; gamma, a third registration of the same command,
    # must not become the sole remaining claimant and install it.
    for name in ("alpha", "gamma"):
        write(fx.source / f"plugins/{name}/scripts/service.yaml", TOOL.format(
            name=name, project=name, commands=f"{name}, shared", dependencies="",
        ))
        write(fx.source / f"plugins/{name}/app/pyproject.toml", (
            f'[project]\nname = "{name}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\nshared = "x:main"\n'
        ))
    write(fx.source / "plugins/.github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./alpha"}],
    })
    commit(fx.source)
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(fx.source / "plugins")}}
    settings["enabledPlugins"]["alpha@adopter-alias"] = True
    write(path, settings)
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.items[ALPHA].state == "conflict" and plan.items[GAMMA].state == "conflict"
    assert "reserved command:shared" in plan.items[GAMMA].reasons
    code, report = fx.install(GAMMA)
    assert code == supplementary.EXIT_BLOCKED and actions(report)[GAMMA] == "blocked"
    assert supplementary.load_receipts(fx.ctx) == {}
    code, message = supplementary.which(fx.ctx, "shared", fx.harness)
    assert code == supplementary.EXIT_FAILED and "cannot be installed" in message and "supplementary install" not in message


def test_aliases_not_applicable_to_this_platform_never_merge_or_block_a_bare_install(tmp_path: Path) -> None:
    # Two enabled aliases of a Windows-only alpha on a Linux host: each alias is excluded before
    # alias merging, so alpha is not-applicable (never a conflict) and the bare install and
    # convergence settle every applicable installable without reporting partial.
    from worktree_manager import supplementary_update as update

    fx = Fixture(tmp_path)
    fx.opt_in()
    path = fx.source / "plugins/alpha/scripts/service.yaml"
    path.write_text(path.read_text(encoding="utf-8") + "    platforms: [windows]\n", encoding="utf-8")
    tool(fx.source, "plugins/beta", "beta")
    tool(fx.source, "plugins/gamma", "gamma")
    write(fx.source / "plugins/.github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./alpha"}],
    })
    commit(fx.source)
    settings_path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(fx.source / "plugins")}}
    settings["enabledPlugins"]["alpha@adopter-alias"] = True
    write(settings_path, settings)
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.complete is True
    assert plan.items[ALPHA].state == "not-applicable" and plan.items[ALPHA].action == "skipped"
    assert not plan.deferred(ALPHA) and not plan.blocked(plan.items)

    def no_retire(*_args: object, **_options: object) -> tuple[int, dict[str, object]]:
        return 0, {"installables": []}

    report = update.converge(fx.ctx, fx.harness, dry_run=True, retire=no_retire)
    rows = cast("list[dict[str, object]]", report["installables"])
    assert {row["id"] for row in rows} == {BETA, GAMMA} and report["state"] == "ok"
    code, report = fx.install()
    assert code == supplementary.EXIT_OK and report.get("result") != "partial"
    assert ALPHA not in actions(report) and set(supplementary.load_receipts(fx.ctx)) == {BETA, GAMMA}


def test_a_bare_install_defers_conflicting_rows_like_unresolved_ones(tmp_path: Path) -> None:
    # alpha and gamma both claim ``shared``: both conflict. A bare install still converges the
    # unrelated beta and reports partial; an explicit request for a conflicting row refuses.
    fx = Fixture(tmp_path)
    fx.opt_in()
    tool(fx.source, "plugins/beta", "beta")
    for name in ("alpha", "gamma"):
        write(fx.source / f"plugins/{name}/scripts/service.yaml", TOOL.format(
            name=name, project=name, commands=f"{name}, shared", dependencies="",
        ))
        write(fx.source / f"plugins/{name}/app/pyproject.toml", (
            f'[project]\nname = "{name}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\nshared = "x:main"\n'
        ))
    commit(fx.source)
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.complete is True and plan.items[ALPHA].state == "conflict" and plan.deferred(GAMMA)
    code, report = fx.install(GAMMA)
    assert code == supplementary.EXIT_BLOCKED and supplementary.load_receipts(fx.ctx) == {}
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED and report["result"] == "partial"
    assert actions(report) == {ALPHA: "blocked", BETA: "install", GAMMA: "blocked"}
    assert set(supplementary.load_receipts(fx.ctx)) == {BETA}
