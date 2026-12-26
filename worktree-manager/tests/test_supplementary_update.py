from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import json
from pathlib import Path
from typing import Any, cast

import pytest
from test_supplementary_install import ALPHA, BETA, GAMMA, Fixture, commit, tool, tree

from worktree_manager import supplementary_install as supplementary, supplementary_update as update
from worktree_manager import supplementary_roster, update_orchestration


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    fixture = Fixture(tmp_path)
    tool(fixture.source, "plugins/gamma", "gamma")
    commit(fixture.source)
    fixture.opt_in()
    return fixture


def results(report: dict[str, object]) -> dict[str, object]:
    return {str(row["id"]): row["result"] for row in cast("list[dict[str, object]]", report["installables"])}


def test_without_enrollment_the_update_step_is_silent_and_writes_nothing(fx: Fixture) -> None:
    said: list[str] = []
    before = tree(fx.home)
    assert update.run_update_step(said.append, context=fx.ctx) == {"state": "not-enrolled"}
    assert said == [] and tree(fx.home) == before


def test_enroll_and_unenroll_never_touch_installations(fx: Fixture) -> None:
    report = update.enroll(fx.ctx, fx.harness, [fx.source])
    assert report["harness"] == str(fx.harness.absolute())
    assert update.load_enrollment(fx.ctx) == (fx.harness.absolute(), [fx.source.absolute()])
    assert update.unenroll(fx.ctx) == {"enrolled": False, "changed": True}
    assert update.load_enrollment(fx.ctx) is None
    assert update.unenroll(fx.ctx)["changed"] is False
    with pytest.raises(ValueError):
        update.enroll(fx.ctx, fx.harness / "missing", [])


def test_one_failing_installable_isolates_only_itself_and_its_dependents(fx: Fixture) -> None:
    update.enroll(fx.ctx, fx.harness, [])
    attempted: list[str] = []

    def install(ctx: supplementary.Context, harness: Path, repositories: Sequence[Path], ids: Sequence[str],
                **options: Any) -> tuple[int, dict[str, object]]:
        attempted.extend(ids)
        if list(ids) == [ALPHA]:
            raise RuntimeError("producer exploded")
        return fx.install(*ids, **options)

    said: list[str] = []
    report = update.run_update_step(said.append, context=fx.ctx, install=install)
    assert attempted == [ALPHA, GAMMA]
    assert results(report) == {ALPHA: "failed", BETA: "skipped", GAMMA: "installed"}
    assert report["state"] == "partial"
    assert set(supplementary.load_receipts(fx.ctx)) == {GAMMA}
    assert any(ALPHA in line and "producer exploded" in line for line in said)


def test_convergence_retires_a_disabled_receipt(fx: Fixture) -> None:
    code, _report = fx.install(GAMMA)
    assert code == supplementary.EXIT_OK
    declaration = fx.ctx.apps_root / "gamma" / "versions" / "1.0" / "application.json"
    declared = json.loads(declaration.read_text(encoding="utf-8"))
    declaration.write_text(json.dumps({**declared, "remove": "gamma.lifecycle:remove"}), encoding="utf-8")
    settings = fx.harness / ".github/copilot/settings.json"
    document = json.loads(settings.read_text(encoding="utf-8"))
    document["enabledPlugins"] = {"gamma@adopter-local": False}
    settings.write_text(json.dumps(document), encoding="utf-8")
    calls: list[str] = []

    def retire(ctx: supplementary.Context, harness: Path, repositories: Sequence[Path], **options: Any
               ) -> tuple[int, dict[str, object]]:
        from worktree_manager import supplementary_retire

        calls.append("retire")
        return supplementary_retire.retire(ctx, harness, repositories, dry_run=True)

    report = update.converge(fx.ctx, fx.harness, retire=retire)
    assert calls == ["retire"] and report["installables"] == []
    assert cast("list[dict[str, object]]", report["retirement"])[0]["action"] == "retire"


def test_post_update_hook_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_say: Any) -> None:
        raise RuntimeError("roster exploded")

    monkeypatch.setattr(update, "run_update_step", boom)
    said: list[str] = []
    update_orchestration._converge_supplementary(said.append)
    assert said == ["supplementary: convergence skipped: roster exploded"]


def test_suggested_install_commands_carry_their_source_context(fx: Fixture) -> None:
    command = supplementary.install_command(ALPHA, fx.harness, [fx.source], windows=False)
    assert command.split()[:4] == ["worktree-manager", "supplementary", "install", ALPHA]
    assert "--harness" in command and str(fx.harness) in command and "--repository" in command
    code, message = supplementary.which(fx.ctx, "alpha", fx.harness)
    assert code == supplementary.EXIT_FAILED and str(fx.harness) in message
    update.enroll(fx.ctx, fx.harness, [])
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == supplementary.EXIT_FAILED


def test_registration_name_must_be_the_primary_command(fx: Fixture) -> None:
    (fx.source / "plugins/gamma/app/pyproject.toml").write_text(
        '[project]\nname = "gamma-dist"\n[project.scripts]\ngamma = "x:main"\ngamma-two = "x:other"\n',
        encoding="utf-8",
    )
    (fx.source / "plugins/gamma/scripts/service.yaml").write_text(
        "name: gamma-two\ntype: tool\nextensions:\n  installable:\n    version: 1\n    project: gamma\n"
        "    commands: [gamma, gamma-two]\n", encoding="utf-8",
    )
    commit(fx.source)
    rows = {
        str(row["id"]): row for row in cast(
            "list[dict[str, object]]", supplementary_roster.plan(fx.harness, (), platform="linux")["installables"],
        )
    }
    malformed = [row for key, row in rows.items() if "gamma" in key]
    assert malformed and malformed[0]["state"] == "malformed"
    assert "primary command gamma" in str(malformed[0].get("error"))

def _install_ok(ctx: supplementary.Context, harness: Path, repositories: Sequence[Path], ids: Sequence[str],
                **options: Any) -> tuple[int, dict[str, object]]:
    return supplementary.EXIT_OK, {"result": "installed"}


def _retire(code: int, rows: list[dict[str, object]]) -> Any:
    def retire(*_args: Any, **_options: Any) -> tuple[int, dict[str, object]]:
        return code, {"installables": rows}

    return retire


def test_converge_is_ok_only_when_complete_unblocked_and_retirement_succeeded(fx: Fixture) -> None:
    update.enroll(fx.ctx, fx.harness, [])
    report = update.converge(fx.ctx, fx.harness, install=_install_ok, retire=_retire(0, []))
    assert report["state"] == "ok" and report["complete"] is True and update.exit_code(report) == 0

    failed_retirement: list[dict[str, object]] = [{"id": ALPHA, "action": "failed"}]
    report = update.converge(fx.ctx, fx.harness, install=_install_ok, retire=_retire(1, failed_retirement))
    assert report["state"] == "partial" and report["retirement_exit"] == 1
    assert update.exit_code(report) == supplementary.EXIT_FAILED


def test_converge_reports_a_blocked_malformed_registration_as_partial(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pyproject = fx.source / "plugins/gamma/app/pyproject.toml"
    pyproject.write_text(pyproject.read_text(encoding="utf-8").replace('name = "gamma"', 'name = ["bad"]'),
                         encoding="utf-8")
    commit(fx.source)
    report = update.converge(fx.ctx, fx.harness, install=_install_ok, retire=_retire(0, []))
    outcomes = results(report)
    # A malformed row blocks only itself: unrelated complete installables still converge.
    assert {key: value for key, value in outcomes.items() if "gamma" in key} and all(
        value == "blocked" for key, value in outcomes.items() if "gamma" in key
    )
    assert outcomes[ALPHA] == "installed" and outcomes[BETA] == "installed"
    assert report["complete"] is False and report["state"] == "partial"
    assert update.exit_code(report) == supplementary.EXIT_BLOCKED

    # Even a complete roster whose only blocked row is not required must not report settled.
    real = supplementary.build_plan

    def only_gamma(*args: Any, **options: Any) -> supplementary.Plan:
        plan = real(*args, **options)
        items = {key: item for key, item in plan.items.items() if "gamma" in key}
        return dataclasses.replace(plan, complete=True, unresolved=[], items=items)

    monkeypatch.setattr(supplementary, "build_plan", only_gamma)
    assert [item.state for item in only_gamma(fx.ctx, fx.harness, []).items.values()] == ["malformed"]
    report = update.converge(fx.ctx, fx.harness, install=_install_ok, retire=_retire(0, []))
    assert report["complete"] is True and list(results(report).values()) == ["blocked"]
    assert report["state"] == "partial" and update.exit_code(report) == supplementary.EXIT_BLOCKED


def test_converge_reports_an_incomplete_roster_and_the_cli_exits_nonzero(
    fx: Fixture, capsys: pytest.CaptureFixture[str],
) -> None:
    update.enroll(fx.ctx, fx.harness, [])
    settings = fx.harness / ".github/copilot/settings.json"
    document = json.loads(settings.read_text(encoding="utf-8"))
    document["extraKnownMarketplaces"]["adopter-local"]["source"]["path"] = str(fx.source.parent / "gone")
    settings.write_text(json.dumps(document), encoding="utf-8")
    said: list[str] = []
    report = update.run_update_step(said.append, context=fx.ctx, install=_install_ok, retire=_retire(0, []))
    assert report["complete"] is False and report["state"] == "partial" and report["unresolved"]
    assert any("roster is incomplete" in line for line in said)
    assert supplementary.main(["converge", "-n"], context=fx.ctx) == supplementary.EXIT_BLOCKED


def test_a_non_string_project_name_is_malformed_without_aborting_the_roster(fx: Fixture) -> None:
    pyproject = fx.source / "plugins/gamma/app/pyproject.toml"
    pyproject.write_text(pyproject.read_text(encoding="utf-8").replace('name = "gamma"', 'name = ["bad"]'),
                         encoding="utf-8")
    commit(fx.source)
    rows = {
        str(row["id"]): row for row in cast(
            "list[dict[str, object]]", supplementary_roster.plan(fx.harness, (), platform="linux")["installables"],
        )
    }
    gamma = [row for key, row in rows.items() if "gamma" in key]
    assert len(gamma) == 1 and gamma[0]["state"] == "malformed" and "non-string name" in str(gamma[0].get("error"))
    assert rows[ALPHA]["state"] != "malformed" and rows[BETA]["state"] != "malformed"


@pytest.mark.parametrize("windows", [True, False], ids=["powershell", "posix"])
def test_suggested_install_commands_are_literal_for_their_shell(windows: bool) -> None:
    harness, repository = Path("C:/repos/$tools"), Path("C:/it's here/adopter")
    command = supplementary.install_command(ALPHA, harness, [repository], windows=windows)
    if windows:
        # PowerShell expands `$` and backticks in double quotes; only single quotes are literal.
        assert command.split()[3] == ALPHA and f"--harness '{harness}'" in command
        assert f"--repository '{str(repository).replace(chr(39), chr(39) * 2)}'" in command
        assert '"' not in command
        assert supplementary.install_command("@x", None, windows=True).split()[3] == "'@x'"
    else:
        import shlex

        assert shlex.split(command)[3:] == [ALPHA, "--harness", str(harness), "--repository", str(repository)]


def test_convergence_derives_the_roster_once_per_reservation_set(
    fx: Fixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = supplementary_roster.plan

    def counting(*args: Any, **options: Any) -> dict[str, object]:
        calls.append("plan")
        return real(*args, **options)

    monkeypatch.setattr(supplementary_roster, "plan", counting)
    retired: list[str] = []

    def retire(*args: Any, derive: supplementary.Derive, **options: Any) -> tuple[int, dict[str, object]]:
        derive(fx.harness, (), platform=fx.ctx.platform)
        retired.append("retire")
        return 0, {"installables": []}

    def install(ctx: supplementary.Context, harness: Path, repositories: Sequence[Path], ids: Sequence[str],
                **options: Any) -> tuple[int, dict[str, object]]:
        return fx.install(*ids, **options)

    report = update.converge(fx.ctx, fx.harness, install=install, retire=retire)
    assert results(report) == {ALPHA: "installed", BETA: "installed", GAMMA: "installed"}, report
    # Without sharing, every per-installable install re-derived the whole roster (2 calls each).
    assert retired == ["retire"] and 1 <= len(calls) <= 2, calls


@pytest.mark.parametrize("arguments", [
    [], ["--phase", "preflight"], ["--phase=preflight"], ["--phase", "runtimes", "--plugin", "x"],
    ["--inventory"], ["--auth-report"], ["--target=x"], ["--detach"], ["--request-status", "id"],
    ["--recover-for-repair"],
])
def test_only_a_full_update_converges_supplementary_installables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arguments: list[str],
) -> None:
    from test_post_update_reconcile_handoff import _FakeRun, _wire_update_steps

    _wire_update_steps(monkeypatch, tmp_path, action="already-current", previous_version="0.20.37-dev1")
    monkeypatch.setattr(update_orchestration, "reconcile_post_update", lambda *_a, **_k: None)
    converged: list[object] = []
    monkeypatch.setattr(update_orchestration, "_converge_supplementary", lambda *a: converged.append(a))
    run = _FakeRun()
    assert update_orchestration.run_update_steps(list(arguments), run, version="0.20.37-dev1") == 0  # type: ignore[arg-type]
    assert len(converged) == (0 if arguments else 1), run.messages
    if arguments:
        assert any(message.startswith("supplementary: convergence skipped for a --") for message in run.messages)
