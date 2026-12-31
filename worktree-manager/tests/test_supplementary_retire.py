from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, cast

import pytest
from test_supplementary_install import ALPHA, BETA, Fixture, commit, tree, write

from worktree_manager import (
    supplementary_install as supplementary,
    supplementary_ownership as ownership,
    supplementary_retire as retirement,
    supplementary_roster as roster,
)
from worktree_manager.footprint_migration_services import launcher_files
from worktree_manager.supplementary_install import Context


class Remover:
    """App-owned removal stand-in: withdraws launchers and selection and reclaims only the slot."""

    def __init__(self, error: Exception | None = None, *, withdraw_first: bool = False, keep_marker: bool = False) -> None:
        self.calls: list[tuple[str, Path, Path]] = []
        self.error = error
        self.withdraw_first = withdraw_first
        self.keep_marker = keep_marker

    def __call__(self, ctx: Context, name: str, installer: Path, workspace: Path, timeout: float) -> Mapping[str, object]:
        self.calls.append((name, installer, workspace))
        resuming = installer.is_relative_to(workspace)
        assert workspace.parent.is_dir() and (resuming or not workspace.exists()) and 0 < timeout <= 600
        root = ctx.apps_root / name
        if self.withdraw_first:
            # The owner retains its controls, withdraws the selection, then fails mid-removal.
            write(workspace / "packet" / "install.py", "# retained controls\n")
            for launcher in launcher_files(ctx.home, [name]):
                launcher.unlink()
            (root / "current-version").unlink()
        if self.error is not None:
            raise self.error
        for launcher in launcher_files(ctx.home, [name]):
            launcher.unlink()
        if not self.keep_marker and (root / "current-version").exists():
            (root / "current-version").unlink()
        shutil.rmtree(root / "versions", ignore_errors=True)
        return {"removed": True}


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    fixture = Fixture(tmp_path)
    fixture.opt_in()
    code, _report = fixture.install(ALPHA)
    assert code == supplementary.EXIT_OK and ALPHA in supplementary.load_receipts(fixture.ctx)
    declaring(fixture, remove=True)
    return fixture


def declaring(fx: Fixture, *, remove: bool, start: bool = False, name: str = "alpha") -> None:
    path = fx.ctx.apps_root / name / "versions" / "1.0" / "application.json"
    declaration = json.loads(path.read_text(encoding="utf-8"))
    declaration.pop("remove", None)
    if remove:
        declaration["remove"] = f"{name}.lifecycle:remove"
    if start:
        declaration["start"] = "alpha.lifecycle:start"
    write(path, declaration)


def enable(fx: Fixture, **plugins: bool) -> None:
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["enabledPlugins"] = {f"{name}@adopter-local": value for name, value in plugins.items()}
    write(path, settings)


def retire(fx: Fixture, remover: Remover | None = None, **options: object) -> tuple[int, dict[str, object]]:
    return retirement.retire(fx.ctx, fx.harness, (), remove=remover or Remover(), **options)  # type: ignore[arg-type]


def row(report: Mapping[str, object], key: str = ALPHA) -> dict[str, object]:
    rows = {str(entry["id"]): entry for entry in cast("list[dict[str, object]]", report["installables"])}
    return rows[key]


def test_registered_and_enabled_installation_is_retained(fx: Fixture) -> None:
    code, report = retire(fx)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain"
    assert ALPHA in supplementary.load_receipts(fx.ctx)


def test_disabled_registration_with_a_live_dependent_is_retained(fx: Fixture) -> None:
    enable(fx, alpha=False, beta=True)
    code, report = retire(fx)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain"
    assert any(BETA in reason for reason in cast("list[str]", row(report)["reasons"]))


@pytest.mark.parametrize("plugins", [{"alpha": False, "beta": False}, {}], ids=["disabled", "unselected"])
def test_disabled_or_unselected_owner_retires_through_app_owned_removal(
    fx: Fixture, plugins: dict[str, bool],
) -> None:
    enable(fx, **plugins)
    data = fx.home / ".alpha" / "settings.json"
    write(data, {"kept": True})
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"
    assert remover.calls and remover.calls[0][1] == fx.ctx.apps_root / "alpha" / "versions" / "1.0" / "install.py"
    assert ALPHA not in supplementary.load_receipts(fx.ctx)
    assert data.is_file() and not launcher_files(fx.home, ["alpha"])
    assert not (fx.ctx.state_dir / "retire").exists() or not any((fx.ctx.state_dir / "retire").iterdir())

    # Idempotent: nothing left to retire.
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and report["installables"] == [] and len(remover.calls) == 1


def test_absent_registration_retires(fx: Fixture) -> None:
    enable(fx, alpha=True, beta=False)
    (fx.source / "plugins/alpha/scripts/service.yaml").unlink()
    commit(fx.source)
    code, report = retire(fx)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"


@pytest.mark.parametrize("damage", ["malformed", "unavailable", "owner"])
def test_indeterminate_sources_retain(fx: Fixture, damage: str) -> None:
    enable(fx, alpha=True, beta=False)
    if damage == "malformed":
        write(fx.source / "plugins/alpha/scripts/service.yaml", "name: [\n")
        commit(fx.source)
    elif damage == "unavailable":
        settings = fx.harness / ".github/copilot/settings.json"
        document = json.loads(settings.read_text(encoding="utf-8"))
        document["extraKnownMarketplaces"]["adopter-local"]["source"]["path"] = str(fx.source.parent / "gone")
        write(settings, document)
    else:
        document = json.loads(fx.ctx.receipts_path.read_text(encoding="utf-8"))
        document["receipts"][ALPHA]["source"]["repository"] = "owner/elsewhere"
        write(fx.ctx.receipts_path, document)
    before = tree(fx.home)
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain"
    assert remover.calls == [] and tree(fx.home) == before


def test_conflicting_registration_is_retained(fx: Fixture) -> None:
    # The registration now claims a name another installable already owns: conflict, not absence.
    decision = retirement.decide(ALPHA, supplementary.load_receipts(fx.ctx)[ALPHA], {
        "sources": {"alpha@adopter-local": {"state": "enabled", "repository": "owner/adopter"}},
        "installables": [{"id": ALPHA, "state": "conflict"}],
    })
    assert decision == (False, "registration is conflict; retained")


def test_dry_run_leaves_the_root_byte_identical(fx: Fixture) -> None:
    enable(fx)
    before = tree(fx.home)
    remover = Remover()
    code, report = retire(fx, remover, dry_run=True)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retire" and report["dry_run"] is True
    assert remover.calls == [] and tree(fx.home) == before


def test_failed_removal_keeps_the_receipt(fx: Fixture) -> None:
    enable(fx)
    code, report = retire(fx, Remover(RuntimeError("owner refused")))
    assert code == supplementary.EXIT_FAILED and row(report)["action"] == "failed"
    assert ALPHA in supplementary.load_receipts(fx.ctx)


def test_without_an_owned_removal_callback_the_installation_is_retained(fx: Fixture) -> None:
    enable(fx)
    declaring(fx, remove=False, start=True)
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain" and remover.calls == []
    assert any("service" in reason for reason in cast("list[str]", row(report)["reasons"]))
    assert ALPHA in supplementary.load_receipts(fx.ctx)


def test_already_absent_installation_drops_only_its_receipt(fx: Fixture) -> None:
    enable(fx)
    shutil.rmtree(fx.ctx.apps_root / "alpha")
    for launcher in launcher_files(fx.home, ["alpha"]):
        launcher.unlink()
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired" and remover.calls == []
    assert ALPHA not in supplementary.load_receipts(fx.ctx)


def test_cli_usage_errors_and_unknown_receipts(fx: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        supplementary.main(["retire", "--harness", str(fx.harness), "--bogus"], context=fx.ctx)
    assert raised.value.code == 2
    code = supplementary.main(["retire", "--harness", str(fx.harness), "plugin:x@o/r/x"], context=fx.ctx)
    assert code == supplementary.EXIT_BLOCKED
    capsys.readouterr()
    code = supplementary.main(["retire", "-n", "--json", "--harness", str(fx.harness)], context=fx.ctx)
    assert code == supplementary.EXIT_OK
    assert row(json.loads(capsys.readouterr().out))["action"] == "retain"


def test_retry_resumes_a_removal_that_withdrew_the_selection_then_failed(fx: Fixture) -> None:
    enable(fx)
    failing = Remover(RuntimeError("interrupted"), withdraw_first=True)
    code, report = retire(fx, failing)
    assert code == supplementary.EXIT_FAILED and row(report)["action"] == "failed"
    assert ALPHA in supplementary.load_receipts(fx.ctx)
    assert supplementary.selected_declaration(fx.ctx, "alpha") is None

    resumed = Remover()
    code, report = retire(fx, resumed)
    workspace = failing.calls[0][2]
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"
    assert resumed.calls == [("alpha", workspace / "packet" / "install.py", workspace)]
    assert ALPHA not in supplementary.load_receipts(fx.ctx) and not workspace.parent.exists()


def test_a_remaining_selection_marker_keeps_the_receipt(fx: Fixture) -> None:
    enable(fx)
    code, report = retire(fx, Remover(keep_marker=True))
    # The slot is gone (no selected declaration) but the marker still publishes the application.
    assert supplementary.selected_declaration(fx.ctx, "alpha") is None
    assert code == supplementary.EXIT_FAILED and row(report)["action"] == "failed"
    assert ALPHA in supplementary.load_receipts(fx.ctx)


@pytest.mark.parametrize("ineligible", ["no-callback", "generation"])
def test_dry_run_reports_the_same_eligibility_as_a_real_retirement(fx: Fixture, ineligible: str) -> None:
    enable(fx)
    if ineligible == "no-callback":
        declaring(fx, remove=False)
    else:
        document = json.loads(fx.ctx.receipts_path.read_text(encoding="utf-8"))
        document["receipts"][ALPHA]["generation"] = "0.9"
        write(fx.ctx.receipts_path, document)
    before = tree(fx.home)
    code, report = retire(fx, dry_run=True)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain" and tree(fx.home) == before
    code, real = retire(fx)
    assert row(real)["action"] == "retain" and row(real)["reasons"] == row(report)["reasons"]


def test_default_removal_launches_without_a_console_window(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import no_window_kwargs

    seen: list[tuple[list[str], dict[str, object]]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, '{"removed": true}\n', "")

    monkeypatch.setattr(subprocess, "run", run)
    installer = fx.ctx.apps_root / "alpha" / "versions" / "1.0" / "install.py"
    result = retirement.default_remove(fx.ctx, "alpha", installer, fx.home.parent / "workspace", 30.0)
    assert result == {"removed": True}
    (argv, kwargs), = seen
    assert argv[5:7] == [str(installer), "uninstall"]
    assert all(kwargs.get(key) == value for key, value in no_window_kwargs().items())


def test_single_component_repository_identities_are_owned() -> None:
    assert retirement._owner("plugin:alpha@adopter/alpha") == ("plugin", "alpha", "adopter", "alpha")
    assert retirement._owner("plugin:alpha@owner/adopter/alpha") == ("plugin", "alpha", "owner/adopter", "alpha")
    assert retirement._owner("repository:adopter/tool") == ("repository", "", "adopter", "tool")
    receipt = {"name": "alpha", "source": {"repository": "adopter"}}
    decision = retirement.decide("plugin:alpha@adopter/alpha", receipt, {
        "sources": {"alpha@local": {"state": "disabled", "repository": "adopter"}}, "installables": [],
    })
    assert decision == (True, "plugin alpha is disabled")


def edit_receipt(fx: Fixture, key: str, **fields: object) -> None:
    document = json.loads(fx.ctx.receipts_path.read_text(encoding="utf-8"))
    for field, value in fields.items():
        if value is None:
            document["receipts"][key].pop(field, None)
        else:
            document["receipts"][key][field] = value
    write(fx.ctx.receipts_path, document)


def with_beta(fx: Fixture, *, remove: bool = True) -> None:
    code, _report = fx.install(BETA)
    assert code == supplementary.EXIT_OK and supplementary.load_receipts(fx.ctx)[BETA]["dependencies"] == [ALPHA]
    declaring(fx, remove=remove, name="beta")


def test_a_receipt_whose_name_is_not_its_identity_is_retained(fx: Fixture) -> None:
    # Removal acts on the receipt's name; a mismatch must never uninstall another application.
    enable(fx)
    edit_receipt(fx, ALPHA, name="beta")
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain" and remover.calls == []
    assert "is not its identity's alpha" in cast("list[str]", row(report)["reasons"])[0]
    assert ALPHA in supplementary.load_receipts(fx.ctx)


@pytest.mark.parametrize("plugins", [{"alpha": False, "beta": False}, {}], ids=["disabled", "unselected"])
def test_dependents_retire_before_their_providers(fx: Fixture, plugins: dict[str, bool]) -> None:
    with_beta(fx)
    enable(fx, **plugins)
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK, report
    assert [call[0] for call in remover.calls] == ["beta", "alpha"]
    assert row(report, BETA)["action"] == row(report)["action"] == "retired"
    assert supplementary.load_receipts(fx.ctx) == {}


def test_a_retained_disabled_dependent_keeps_its_provider(fx: Fixture) -> None:
    with_beta(fx, remove=False)
    enable(fx, alpha=False, beta=False)
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and remover.calls == []
    assert row(report, BETA)["action"] == row(report)["action"] == "retain"
    assert f"still installed: {BETA}; retained" in cast("list[str]", row(report)["reasons"])
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}


@pytest.mark.parametrize("damage", ["malformed", "unknown"])
def test_a_dependent_with_indeterminate_dependencies_keeps_its_provider(fx: Fixture, damage: str) -> None:
    with_beta(fx)
    if damage == "malformed":
        # Beta's registration cannot be parsed (retained): its current edges are unknown, so the
        # installed beta holds alpha as a possible dependency.
        enable(fx, alpha=False, beta=True)
        write(fx.source / "plugins/beta/scripts/service.yaml", "name: [\n")
        commit(fx.source)
        expected = f"still installed: {BETA} (dependencies unknown); retained"
    else:
        # A receipt without recorded edges and no readable row: its dependencies are unknown.
        enable(fx)
        edit_receipt(fx, BETA, dependencies=None, source={"repository": "owner/elsewhere"})
        expected = f"still installed: {BETA} (dependencies unknown); retained"
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and remover.calls == [] and row(report, BETA)["action"] == "retain"
    assert row(report)["action"] == "retain" and expected in cast("list[str]", row(report)["reasons"]), report
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}


def test_a_concurrently_changed_receipt_fails_only_that_installable(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_beta(fx)
    enable(fx)
    original = retirement._delete_receipt

    def racing(ctx: Context, key: str, *args: Any) -> None:
        if key == ALPHA:
            raise ValueError(f"receipt {key} changed concurrently; re-plan")
        original(ctx, key, *args)

    monkeypatch.setattr(retirement, "_delete_receipt", racing)
    edit_receipt(fx, BETA, dependencies=[])  # independent of alpha, so alpha still proceeds
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_FAILED and [call[0] for call in remover.calls] == ["alpha", "beta"]
    assert row(report)["action"] == "failed" and row(report, BETA)["action"] == "retired"
    assert "changed concurrently" in cast("list[str]", row(report)["reasons"])[-1]
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA}


def test_a_dependent_published_after_planning_keeps_its_provider(fx: Fixture) -> None:
    # An overlapping installation from another selection publishes a dependent of alpha after
    # this retirement read its receipts; the claim re-checks the latest receipts.
    with_beta(fx)
    dependent = supplementary.load_receipts(fx.ctx)[BETA]
    document = json.loads(fx.ctx.receipts_path.read_text(encoding="utf-8"))
    del document["receipts"][BETA]
    write(fx.ctx.receipts_path, document)
    enable(fx, alpha=False, beta=False)

    def overlapping(*args: Any, **kwargs: Any) -> dict[str, object]:
        result = roster.plan(*args, **kwargs)
        supplementary._merge_receipts(fx.ctx, {BETA: dependent})
        return result

    remover = Remover()
    code, report = retirement.retire(fx.ctx, fx.harness, (), [ALPHA], remove=remover, derive=overlapping)
    assert code == supplementary.EXIT_OK and remover.calls == [] and row(report)["action"] == "retain"
    assert f"still installed: {BETA}; retained" in cast("list[str]", row(report)["reasons"])
    assert supplementary.selected_declaration(fx.ctx, "alpha") is not None
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}


def records(fx: Fixture, kind: str) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads((fx.ctx.state_dir / "ownership.json").read_text(encoding="utf-8"))[kind])


def snapshot(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_a_provider_leased_by_an_installation_in_progress_is_retained(fx: Fixture) -> None:
    enable(fx, alpha=False, beta=False)
    held, busy = ownership.lease(fx.ctx, installed=[ALPHA], publishing=[], recovered={}, lifetime=60.0)
    assert held is not None and busy == ""
    leased = "an installation in progress depends on it; retained"
    before = snapshot(fx.home)
    preview = retire(fx, dry_run=True)
    assert snapshot(fx.home) == before, "a dry run writes nothing"
    remover = Remover()
    # The preview makes the same ownership decision as the real run.
    for code, result in (preview, retire(fx, remover)):
        assert code == supplementary.EXIT_OK and row(result)["action"] == "retain"
        assert leased in cast("list[str]", row(result)["reasons"])
    assert remover.calls == [] and supplementary.selected_declaration(fx.ctx, "alpha") is not None

    ownership.release(fx.ctx, "another-owner")
    assert held in records(fx, "leases"), "only the owner's token releases its lease"
    ownership.release(fx.ctx, held)
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"
    assert records(fx, "retiring") == {} and records(fx, "leases") == {}


def test_overlapping_retirements_never_share_or_clear_a_claim(fx: Fixture) -> None:
    enable(fx, alpha=False, beta=False)
    nested: list[tuple[int, dict[str, object]]] = []
    claims: list[dict[str, Any]] = []

    class Overlapping(Remover):
        def __call__(self, ctx: Context, name: str, installer: Path, workspace: Path, timeout: float) -> Mapping[str, object]:
            # A second retire/update run starts while this removal is still running.
            second = Remover()
            nested.append(retire(fx, second))
            assert second.calls == []
            claims.append(dict(records(fx, "retiring")))
            return super().__call__(ctx, name, installer, workspace, timeout)

    code, report = retire(fx, Overlapping())
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"
    second_code, second = nested[0]
    assert second_code == supplementary.EXIT_OK and row(second)["action"] == "retain"
    assert "another retirement of it is in progress; retained" in cast("list[str]", row(second)["reasons"])
    assert list(claims[0]) == [ALPHA], "the second run left the first run's claim in place"
    assert records(fx, "retiring") == {} and supplementary.load_receipts(fx.ctx) == {}


def test_a_stale_owner_never_releases_a_live_claim(fx: Fixture) -> None:
    generation = supplementary.load_receipts(fx.ctx)[ALPHA]["generation"]
    token, reason = ownership.claim(fx.ctx, ALPHA, generation, lambda _receipts: [], 60.0)
    assert token is not None and reason == ""
    again, reason = ownership.claim(fx.ctx, ALPHA, generation, lambda _receipts: [], 60.0)
    assert again is None and "another retirement" in reason
    ownership.unclaim(fx.ctx, ALPHA, "stale-owner")
    assert records(fx, "retiring")[ALPHA]["token"] == token
    ownership.unclaim(fx.ctx, ALPHA, token)
    assert records(fx, "retiring") == {}


def test_an_installation_does_not_build_on_a_provider_being_retired(fx: Fixture) -> None:
    generation = supplementary.load_receipts(fx.ctx)[ALPHA]["generation"]
    token, _reason = ownership.claim(fx.ctx, ALPHA, generation, lambda _receipts: [], 60.0)
    assert token is not None
    code, report = fx.install(BETA, timeout=1.0)
    assert code == supplementary.EXIT_FAILED and "being retired" in str(report["error"])
    assert BETA not in supplementary.load_receipts(fx.ctx)

    ownership.unclaim(fx.ctx, ALPHA, token)
    code, _report = fx.install(BETA)
    assert code == supplementary.EXIT_OK and supplementary.load_receipts(fx.ctx)[BETA]["dependencies"] == [ALPHA]
    assert records(fx, "leases") == {}


def test_a_recovered_dependency_is_leased_until_its_dependent_is_published(fx: Fixture) -> None:
    # Alpha's selected generation lost its receipt, so installing beta recovers it; a retirement
    # under another selection during beta's construction must not remove the recovered alpha.
    document = json.loads(fx.ctx.receipts_path.read_text(encoding="utf-8"))
    del document["receipts"][ALPHA]
    write(fx.ctx.receipts_path, document)
    during: list[tuple[int, dict[str, object]]] = []
    remover = Remover()

    def overlapping_retirement() -> None:
        assert ALPHA in supplementary.load_receipts(fx.ctx), "recovered with the lease, before construction"
        enable(fx, alpha=False, beta=False)
        during.append(retire(fx, remover))

    fx.during_construct.append(overlapping_retirement)
    code, report = fx.install(BETA)
    assert code == supplementary.EXIT_OK, report
    retire_code, retired = during[0]
    assert retire_code == supplementary.EXIT_OK and row(retired)["action"] == "retain" and remover.calls == []
    assert "an installation in progress depends on it; retained" in cast("list[str]", row(retired)["reasons"])
    assert supplementary.selected_declaration(fx.ctx, "alpha") is not None
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA} and records(fx, "leases") == {}


def aliased(fx: Fixture, selections: Mapping[str, bool]) -> None:
    """Select plugins through two marketplaces of one source repository (one qualified identity each)."""
    alias = fx.source / "plugins"
    write(alias / ".github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": n, "source": f"./{n}"} for n in ("alpha", "beta")],
    })
    commit(fx.source)
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(alias)}}
    settings["enabledPlugins"] = dict(selections)
    write(path, settings)


@pytest.mark.parametrize("enabled_alias", ["adopter-alias", "adopter-local"])
def test_an_identity_still_enabled_through_another_alias_is_retained(fx: Fixture, enabled_alias: str) -> None:
    aliased(fx, {f"alpha@{alias}": alias == enabled_alias for alias in ("adopter-alias", "adopter-local")})
    remover = Remover()
    preview = retire(fx, dry_run=True)
    for code, report in (preview, retire(fx, remover)):
        assert code == supplementary.EXIT_OK and row(report)["action"] == "retain"
        assert any(reason.startswith("registered by 2 selections (candidate, disabled)") for reason in cast("list[str]", row(report)["reasons"]))
    assert remover.calls == [] and ALPHA in supplementary.load_receipts(fx.ctx)


def test_a_malformed_registration_under_another_selection_retains_the_identity(fx: Fixture) -> None:
    # The enabled selection's registration is unreadable (so it has no qualified id); the disabled
    # selection's well-formed row for the same identity must not authorize removal on its own.
    alias = fx.source / "alias"
    shutil.copytree(fx.source / "plugins" / "alpha", alias / "plugins" / "alpha")
    write(alias / ".github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./plugins/alpha"}],
    })
    commit(fx.source)
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(alias)}}
    settings["enabledPlugins"] = {"alpha@adopter-alias": True, "alpha@adopter-local": False}
    write(path, settings)
    remover = Remover()
    for code, report in (retire(fx, dry_run=True), retire(fx, remover)):
        assert code == supplementary.EXIT_OK and row(report)["action"] == "retain"
        assert "plugin alpha's registration is malformed or unavailable; retained" in cast("list[str]", row(report)["reasons"])
    assert remover.calls == [] and ALPHA in supplementary.load_receipts(fx.ctx)



def test_a_malformed_dependent_identity_still_protects_its_readable_providers(fx: Fixture) -> None:
    # beta's installed generation recorded no edges; its readable registration now declares alpha.
    # An enabled alias selection of beta that cannot be read makes beta's merged verdict malformed,
    # but its parsed edge still holds disabled alpha.
    with_beta(fx)
    edit_receipt(fx, BETA, dependencies=[])
    alias = fx.source / "alias"
    write(alias / ".github/plugin/marketplace.json", {"name": "adopter-alias", "plugins": []})
    commit(fx.source)
    path = fx.harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(alias)}}
    settings["enabledPlugins"] = {"alpha@adopter-local": False, "beta@adopter-local": True, "beta@adopter-alias": True}
    write(path, settings)
    remover = Remover()
    for code, report in (retire(fx, dry_run=True), retire(fx, remover)):
        assert code == supplementary.EXIT_OK and row(report, BETA)["action"] == "retain"
        assert row(report)["action"] == "retain", report
        assert f"still installed: {BETA}; retained" in cast("list[str]", row(report)["reasons"])
    assert remover.calls == [] and set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}

@pytest.mark.parametrize("enabled_alias", ["adopter-alias", "adopter-local"])
def test_an_identity_selected_inconsistently_is_not_installed(fx: Fixture, enabled_alias: str) -> None:
    aliased(fx, {
        "alpha@adopter-local": True,
        **{f"beta@{alias}": alias == enabled_alias for alias in ("adopter-alias", "adopter-local")},
    })
    code, report = fx.install(BETA)
    assert code != supplementary.EXIT_OK and BETA not in supplementary.load_receipts(fx.ctx), report
    assert "registered by 2 selections" in json.dumps(report)


@pytest.mark.parametrize("enabled_alias", ["adopter-alias", "adopter-local"])
def test_an_uninstalled_dependent_live_through_any_alias_keeps_its_provider(fx: Fixture, enabled_alias: str) -> None:
    aliased(fx, {
        "alpha@adopter-alias": False, "alpha@adopter-local": False,
        **{f"beta@{alias}": alias == enabled_alias for alias in ("adopter-alias", "adopter-local")},
    })
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retain" and remover.calls == []
    assert f"still required by {BETA}; retained" in cast("list[str]", row(report)["reasons"])


def test_a_dependent_republished_after_this_run_retired_it_keeps_its_provider(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with_beta(fx)
    republished = supplementary.load_receipts(fx.ctx)[BETA]
    enable(fx, alpha=False, beta=False)
    original = ownership.claim

    def republishing(ctx: Context, key: str, *args: Any) -> tuple[str | None, str]:
        if key == ALPHA:
            # Another installation republished beta (and released its lease) after beta retired.
            supplementary._merge_receipts(ctx, {BETA: republished})
        return original(ctx, key, *args)

    monkeypatch.setattr(ownership, "claim", republishing)
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and [call[0] for call in remover.calls] == ["beta"]
    assert row(report, BETA)["action"] == "retired" and row(report)["action"] == "retain"
    assert f"still installed: {BETA}; retained" in cast("list[str]", row(report)["reasons"])
    assert supplementary.selected_declaration(fx.ctx, "alpha") is not None


@pytest.mark.parametrize("race", ["newer-receipt", "new-dependent", "lease"])
def test_the_receipt_is_deleted_only_after_revalidation(fx: Fixture, race: str) -> None:
    # Removal runs without the lock; whatever changed meanwhile is re-checked before the
    # receipt is deleted, and a republished or newer receipt is never deleted.
    enable(fx, alpha=False, beta=False)
    newer = {**supplementary.load_receipts(fx.ctx)[ALPHA], "generation": "2.0"}

    class Racing(Remover):
        def __call__(self, ctx: Context, name: str, installer: Path, workspace: Path, timeout: float) -> Mapping[str, object]:
            result = super().__call__(ctx, name, installer, workspace, timeout)
            if race == "newer-receipt":
                supplementary._merge_receipts(ctx, {ALPHA: newer})
            elif race == "new-dependent":
                supplementary._merge_receipts(ctx, {BETA: {
                    "id": BETA, "name": "beta", "commands": ["beta"], "generation": "1.0", "dependencies": [ALPHA],
                }})
            else:
                document = json.loads((ctx.state_dir / "ownership.json").read_text(encoding="utf-8"))
                document["leases"]["other"] = {"token": "other", "keys": [ALPHA], "expires": 4102444800}
                write(ctx.state_dir / "ownership.json", document)
            return result

    code, report = retirement.retire(fx.ctx, fx.harness, (), [ALPHA], remove=Racing())
    assert code == supplementary.EXIT_FAILED and row(report)["action"] == "failed"
    assert "receipt was not removed" in cast("list[str]", row(report)["reasons"])[-1]
    receipts = supplementary.load_receipts(fx.ctx)
    assert ALPHA in receipts and (race != "newer-receipt" or receipts[ALPHA]["generation"] == "2.0")
    assert ALPHA not in records(fx, "retiring")


def test_a_superseded_generations_retained_removal_is_kept_not_resumed(fx: Fixture) -> None:
    # Retiring 1.0 fails after withdrawing its selection, leaving 1.0's controls; an update then
    # installs 2.0. The next retirement removes 2.0 through its own controls and keeps 1.0's.
    enable(fx, alpha=False, beta=False)
    code, report = retire(fx, Remover(RuntimeError("interrupted"), withdraw_first=True))
    assert code == supplementary.EXIT_FAILED and row(report)["action"] == "failed"
    stale = retirement._key_root(fx.ctx, ALPHA) / retirement._digest("1.0")
    assert json.loads((stale / "owner.json").read_text(encoding="utf-8")) == {"id": ALPHA, "generation": "1.0"}
    assert (stale / "workspace" / "packet" / "install.py").is_file()
    fx.put_installed("alpha", {**fx.declaration("alpha"), "remove": "alpha.lifecycle:remove"}, "2.0")
    edit_receipt(fx, ALPHA, generation="2.0")

    remover = Remover()
    preview = retire(fx, dry_run=True)
    code, report = retire(fx, remover)
    for result in (preview, (code, report)):
        assert result[0] == supplementary.EXIT_OK and row(result[1])["action"] in {"retire", "retired"}
        assert any("superseded removal state retained (not resumed)" in reason and f"{stale} (generation 1.0)" in reason
                   for reason in cast("list[str]", row(result[1])["reasons"]))
    (name, installer, workspace), = remover.calls
    assert installer == fx.ctx.apps_root / "alpha" / "versions" / "2.0" / "install.py"
    assert workspace.parent == retirement._key_root(fx.ctx, ALPHA) / retirement._digest("2.0")
    assert not workspace.parent.exists()
    assert ALPHA not in supplementary.load_receipts(fx.ctx) and not launcher_files(fx.home, ["alpha"])
    assert (stale / "workspace" / "packet" / "install.py").is_file(), "unknown older state is never deleted"


def test_owners_whose_names_encode_alike_never_share_or_resume_removal_state(fx: Fixture) -> None:
    # Distinct owners that a lossy path encoding would map to one directory.
    other = "plugin:alpha@owner_adopter/alpha"
    assert re.sub(r"[^A-Za-z0-9._-]", "_", ALPHA) == re.sub(r"[^A-Za-z0-9._-]", "_", other)
    assert retirement._key_root(fx.ctx, ALPHA) != retirement._key_root(fx.ctx, other)
    assert retirement._workspace(fx.ctx, ALPHA, {"generation": "1.0"}) != retirement._workspace(
        fx.ctx, other, {"generation": "1.0"})
    # Another owner's removal state planted at this owner's location is never run.
    enable(fx, alpha=False, beta=False)
    planted = retirement._workspace(fx.ctx, ALPHA, {"generation": "1.0"})
    write(planted / "packet" / "install.py", "# another owner's controls\n")
    write(planted.parent / "owner.json", {"id": other, "generation": "1.0"})
    remover = Remover()
    for dry_run in (True, False):
        code, report = retire(fx, remover, dry_run=dry_run)
        assert row(report)["action"] == "retain" and remover.calls == []
        assert any("no matching owner record; retained (not run)" in reason
                   for reason in cast("list[str]", row(report)["reasons"]))
    assert ALPHA in supplementary.load_receipts(fx.ctx) and (planted / "packet" / "install.py").is_file()


@pytest.mark.parametrize("record", [None, "garbage", {"id": ALPHA, "generation": "0.9"}])
def test_removal_state_without_a_matching_owner_record_is_retained_not_run(fx: Fixture, record: object) -> None:
    enable(fx, alpha=False, beta=False)
    generation_dir = retirement._workspace(fx.ctx, ALPHA, {"generation": "1.0"}).parent
    write(generation_dir / "workspace" / "packet" / "install.py", "# unverified controls\n")
    if record is not None:
        (generation_dir / "owner.json").write_text(json.dumps(record) if isinstance(record, dict) else str(record))
    remover = Remover()
    code, report = retire(fx, remover)
    assert row(report)["action"] == "retain" and remover.calls == [] and ALPHA in supplementary.load_receipts(fx.ctx)
    assert (generation_dir / "workspace" / "packet" / "install.py").is_file()


def test_legacy_layout_removal_state_is_reported_and_never_run_or_deleted(fx: Fixture) -> None:
    enable(fx, alpha=False, beta=False)
    legacy = fx.ctx.state_dir / "retire" / re.sub(r"[^A-Za-z0-9._-]", "_", ALPHA) / "1.0" / "workspace"
    write(legacy / "packet" / "install.py", "# legacy controls\n")
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK and row(report)["action"] == "retired"
    assert [call[1] for call in remover.calls] == [fx.ctx.apps_root / "alpha" / "versions" / "1.0" / "install.py"]
    assert any("(unverified legacy layout)" in reason for reason in cast("list[str]", row(report)["reasons"]))
    assert (legacy / "packet" / "install.py").is_file()


@pytest.mark.parametrize("selection", ["late", "alpha"])
def test_retirement_is_owner_scoped_under_an_incomplete_roster(fx: Fixture, selection: str) -> None:
    # An unavailable source blocks retirement only of receipts it might own: those of its plugin name.
    enable(fx, alpha=False, beta=False)
    settings = fx.harness / ".github/copilot/settings.json"
    document = json.loads(settings.read_text(encoding="utf-8"))
    document["extraKnownMarketplaces"]["late-local"] = {"source": {"source": "directory", "path": str(fx.source.parent / "gone")}}
    document["enabledPlugins"][f"{selection}@late-local"] = True
    write(settings, document)
    assert supplementary.build_plan(fx.ctx, fx.harness).complete is False
    remover = Remover()
    code, report = retire(fx, remover)
    assert code == supplementary.EXIT_OK
    if selection == "late":
        assert row(report)["action"] == "retired" and ALPHA not in supplementary.load_receipts(fx.ctx)
    else:
        assert row(report)["action"] == "retain" and remover.calls == []
        assert "alpha@late-local is source-unavailable; retained" in cast("list[str]", row(report)["reasons"])
