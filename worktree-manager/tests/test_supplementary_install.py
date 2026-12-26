from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, cast

import pytest
from agent_procutil import no_window_kwargs

from worktree_manager import supplementary_install as supplementary, supplementary_roster
from worktree_manager.supplementary_install import Context, install, qualify_installed

TOOL = """name: {name}
type: tool
extensions:
  installable:
    version: 1
    project: {project}
    commands: [{commands}]
    dependencies: [{dependencies}]
"""
ALPHA = "plugin:alpha@owner/adopter/alpha"
BETA = "plugin:beta@owner/adopter/beta"
GAMMA = "plugin:gamma@owner/adopter/gamma"


def write(path: Path, text: str | object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=True, timeout=60, **no_window_kwargs(),
    )
    return str(result.stdout.decode()).strip()


def commit(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "fixture")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def tool(root: Path, base: str, name: str, *, deps: str = "") -> None:
    write(root / base / "scripts/service.yaml", TOOL.format(name=name, project=name, commands=name, dependencies=deps))
    write(root / base / "app/pyproject.toml", f'[project]\nname = "{name}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\n')


class Fixture:
    def __init__(self, tmp_path: Path) -> None:
        self.harness, self.source = tmp_path / "harness", tmp_path / "adopter"
        self.home = tmp_path / "home"
        self.ctx = Context.for_home(self.home, "linux")
        git(tmp_path, "init", "-q", str(self.source))
        git(self.source, "remote", "add", "origin", "https://example.invalid/owner/adopter.git")
        names = ("alpha", "beta", "gamma")
        write(self.source / ".github/plugin/marketplace.json", {
            "name": "adopter-local", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in names],
        })
        for name in names:
            write(self.source / "plugins" / name / "plugin.json", {"name": name})
        tool(self.source, "plugins/alpha", "alpha")
        tool(self.source, "plugins/beta", "beta", deps=ALPHA)
        write(self.source / "pyproject.toml", "[tool.copilot-extensions.python-projects]\n" + "\n".join(
            f'{n} = "plugins/{n}/app"' for n in names
        ) + "\n")
        commit(self.source)
        write(self.harness / ".github/copilot/settings.json", {
            "extraKnownMarketplaces": {"adopter-local": {"source": {"source": "directory", "path": str(self.source)}}},
            "enabledPlugins": {"alpha@adopter-local": True, "beta@adopter-local": True, "gamma@adopter-local": True},
        })
        self.calls: list[str] = []
        self.codes: list[int] = []
        self.sleeps: list[float] = []
        self.receipts_at_construct: list[bytes | None] = []
        self.launchers = True
        self.during_construct: list[Callable[[], None]] = []
        self.projects: dict[str, str] = {}

    @property
    def commit(self) -> str:
        return git(self.source, "rev-parse", "HEAD")

    def opt_in(self) -> None:
        write(self.home / ".copilot-extensions" / "install-footprint", "new\n")

    def declaration(self, name: str, commit: str | None = None) -> dict[str, object]:
        return {
            "name": name, "commands": [name], "root_environment": name.upper() + "_ROOT",
            "construction": {
                "runtime_version": "1.0",
                "identity": {"runtime_source": {"source_commit": commit or self.commit}},
            },
        }

    def put_installed(
        self, name: str, declaration: Mapping[str, object], version: str = "1.0", *, launchers: bool = True,
    ) -> None:
        root = self.ctx.apps_root / name
        write(root / "versions" / version / "application.json", declaration)
        write(root / "current-version", version)
        for command in cast("list[str]", declaration["commands"]) if launchers else []:
            write(self.home / ".local" / "bin" / (f"{command}.cmd" if os.name == "nt" else command), "launcher")

    def produce(
        self, checkout: Path, commit: str, ref: str, projects: tuple[str, ...], output: Path, deadline: float,
    ) -> Mapping[str, Path]:
        self.calls.append(f"produce:{','.join(projects)}")
        assert checkout == self.source and commit == self.commit and ref == "refs/remotes/origin/main"
        return {project: output / "profiles" / project / "snapshot" for project in projects}

    def export(
        self, snapshots: Mapping[str, Path], dependencies: Mapping[str, tuple[str, ...]], projects: Mapping[str, str],
        output: Path, deadline: float,
    ) -> Path:
        self.calls.append(f"export:{','.join(snapshots)}")
        self.projects = dict(projects)
        write(output / "footprint.json", {
            "schema": "copilot-extensions.application-footprint", "version": 1,
            "apps": [{"name": n, "version": "1.0", "dependencies": list(dependencies.get(n, ()))} for n in snapshots],
        })
        for name in snapshots:
            write(output / "apps" / name / "application.json", self.declaration(name))
        return output

    def construct(self, argv: list[str]) -> int:
        self.calls.append("construct:" + " ".join(a for a in argv if not os.path.isabs(a)))
        path = self.ctx.receipts_path
        self.receipts_at_construct.append(path.read_bytes() if path.exists() else None)
        for action in self.during_construct:
            action()
        code = self.codes.pop(0) if self.codes else 0
        if code == 0 and "--stage" not in argv:
            footprint = Path(argv[0])
            for row in json.loads((footprint / "footprint.json").read_text(encoding="utf-8"))["apps"]:
                declaration = json.loads((footprint / "apps" / row["name"] / "application.json").read_text(encoding="utf-8"))
                self.put_installed(row["name"], declaration, launchers=self.launchers)
        return code

    def install(self, *ids: str, **options: Any) -> tuple[int, dict[str, object]]:
        return install(
            self.ctx, self.harness, (), ids, produce=self.produce, export=self.export,
            construct=self.construct, qualify=ready, sleep=self.sleeps.append, **options,
        )


def ready(ctx: Context, name: str, commands: tuple[str, ...], commit: str) -> str | None:
    return qualify_installed(ctx, name, commands, commit, complete=lambda _root, _version: True)


@pytest.fixture
def fx(tmp_path: Path) -> Fixture:
    return Fixture(tmp_path)


def actions(report: Mapping[str, object]) -> dict[str, str]:
    return {str(row["id"]): str(row["action"]) for row in cast("list[dict[str, object]]", report["installables"])}


def reasons(report: Mapping[str, object], key: str) -> list[str]:
    rows = {str(row["id"]): row for row in cast("list[dict[str, object]]", report["installables"])}
    return cast("list[str]", rows[key].get("reasons", []))


def tree(root: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
        for path in sorted(root.rglob("*"))
    } if root.exists() else {}


def test_dry_run_reports_actions_and_leaves_the_install_root_byte_identical(fx: Fixture) -> None:
    fx.opt_in()
    before = tree(fx.home)
    code, report = fx.install(dry_run=True)
    assert code == supplementary.EXIT_OK
    assert actions(report) == {ALPHA: "install", BETA: "install"}
    rows = cast("list[dict[str, object]]", report["installables"])
    assert rows[0]["steps"] == ["produce", "export", "stage", "activate"]
    assert fx.calls == []
    assert tree(fx.home) == before


def test_legacy_selector_refuses_naming_the_selector_and_writes_nothing(fx: Fixture) -> None:
    before = tree(fx.home)
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED
    selector = str(fx.home / ".copilot-extensions" / "install-footprint")
    assert any(selector in reason and "legacy" in reason for reason in reasons(report, ALPHA))
    assert fx.calls == [] and tree(fx.home) == before


def test_reservations_block_before_any_producer_call(fx: Fixture) -> None:
    fx.opt_in()
    # A first-party application already owns the name 'alpha' at another commit.
    fx.put_installed("alpha", fx.declaration("alpha", "f" * 40))
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED
    assert actions(report)[ALPHA] == "blocked" and "conflict" in reasons(report, ALPHA)
    assert fx.calls == []

    shutil.rmtree(fx.ctx.apps_root / "alpha")
    for launcher in (fx.home / ".local" / "bin").iterdir():
        launcher.unlink()
    write(fx.ctx.receipts_path, {"schema": supplementary.RECEIPTS_SCHEMA, "version": 1, "receipts": {
        "repository:owner/other/tool": {"id": "repository:owner/other/tool", "name": "tool", "commands": ["beta"]},
    }})
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK
    code, report = fx.install(BETA)
    assert code == supplementary.EXIT_BLOCKED
    assert "command beta is owned by repository:owner/other/tool" in reasons(report, BETA)


def test_receipt_alone_is_not_reuse_and_a_qualified_generation_is(fx: Fixture) -> None:
    fx.opt_in()
    write(fx.ctx.receipts_path, {"schema": supplementary.RECEIPTS_SCHEMA, "version": 1, "receipts": {
        ALPHA: {"id": ALPHA, "name": "alpha", "commands": ["alpha"], "generation": "1.0", "version": "1.0",
                "source": {"repository": "owner/adopter", "ref": "refs/remotes/origin/main", "commit": fx.commit,
                           "registration": "plugins/alpha/scripts/service.yaml"}},
    }})
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.items[ALPHA].action == "install"

    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and report["result"] == "installed"
    assert fx.calls[:2] == ["produce:alpha", "export:alpha"]
    assert fx.calls[2].startswith("construct:--apps-root --apply --app alpha --timeout ")
    receipts = supplementary.load_receipts(fx.ctx)
    assert receipts[ALPHA]["generation"] == "1.0" and receipts[ALPHA]["source"]["commit"] == fx.commit

    fx.calls.clear()
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and actions(report) == {ALPHA: "reused"}
    assert fx.calls == []

    # Losing completion evidence disqualifies the warm path.
    unready = supplementary.build_plan(fx.ctx, fx.harness)
    assert unready.items[ALPHA].action == "install"


def test_dependency_closure_is_exported_in_order_and_receipts_follow_activation(fx: Fixture) -> None:
    fx.opt_in()
    code, report = fx.install(BETA)
    assert code == supplementary.EXIT_OK
    assert fx.calls[:2] == ["produce:alpha,beta", "export:alpha,beta"]
    assert "--app alpha --app beta" in fx.calls[2]
    assert fx.receipts_at_construct == [None]
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, BETA}
    assert not any((fx.ctx.state_dir / name).exists() and any((fx.ctx.state_dir / name).iterdir())
                   for name in ("prepared", "exports"))


def test_failed_construction_writes_no_receipt_and_is_not_retried(fx: Fixture) -> None:
    fx.opt_in()
    fx.codes = [1]
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_FAILED
    assert "recovery-status" in str(report["error"])
    assert [call.split(":")[0] for call in fx.calls] == ["produce", "export", "construct"]
    assert fx.sleeps == [] and not fx.ctx.receipts_path.exists()


def test_busy_is_retried_after_replanning_then_succeeds(fx: Fixture) -> None:
    fx.opt_in()
    fx.codes = [75]
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and report["result"] == "installed"
    assert [call.split(":")[0] for call in fx.calls] == ["produce", "export", "construct"] * 2
    assert len(fx.sleeps) == 1


def test_busy_until_the_deadline_fails_without_replay(fx: Fixture) -> None:
    fx.opt_in()
    fx.codes = [75, 75, 75]
    code, report = install(
        fx.ctx, fx.harness, (), (ALPHA,), produce=fx.produce, export=fx.export, construct=fx.construct,
        qualify=ready, sleep=fx.sleeps.append, clock=lambda: 0.0, timeout=1.0,
    )
    assert code == supplementary.EXIT_FAILED and "busy" in str(report["error"])
    assert fx.sleeps == [] and not fx.ctx.receipts_path.exists()


def test_stage_reports_staged_and_records_no_receipt(fx: Fixture) -> None:
    fx.opt_in()
    code, report = fx.install(ALPHA, stage=True)
    assert code == supplementary.EXIT_OK and report["result"] == "staged"
    assert "--stage" in fx.calls[-1]
    assert not fx.ctx.receipts_path.exists()


def test_missing_receipt_is_recovered_from_the_installed_declaration(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    original = supplementary.load_receipts(fx.ctx)
    fx.ctx.receipts_path.unlink()
    fx.calls.clear()
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[ALPHA].action == "recover"
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and actions(report)[ALPHA] == "recover"
    assert fx.calls == []
    assert supplementary.load_receipts(fx.ctx) == original


def test_uninstalled_first_party_dependency_blocks(fx: Fixture) -> None:
    fx.opt_in()
    tool(fx.source, "plugins/gamma", "gamma", deps="first-party:agent-vault")
    commit(fx.source)
    code, report = fx.install(dry_run=True)
    assert code == supplementary.EXIT_BLOCKED
    assert actions(report) == {ALPHA: "install", BETA: "install", GAMMA: "blocked"}
    assert fx.install(ALPHA, BETA, dry_run=True)[0] == supplementary.EXIT_OK
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    assert plan.items[GAMMA].action == "blocked"
    assert "first-party:agent-vault is not installed" in plan.items[GAMMA].reasons
    assert supplementary.main(["install", GAMMA, "--harness", str(fx.harness)], context=fx.ctx) == 3

    fx.put_installed("agent-vault", {"name": "agent-vault", "commands": ["agent-vault"]})
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[GAMMA].action == "install"


def test_canonical_first_party_names_are_reserved_without_an_installation(fx: Fixture) -> None:
    fx.opt_in()
    write(fx.source / "plugins/gamma/scripts/service.yaml", TOOL.format(
        name="agent-vault", project="gamma", commands="agent-vault", dependencies="",
    ))
    write(fx.source / "plugins/gamma/app/pyproject.toml", '[project]\nname = "gamma"\nversion = "1.0"\n[project.scripts]\nagent-vault = "x:main"\n')
    commit(fx.source)
    assert not fx.ctx.apps_root.exists()
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    claimant = plan.items["plugin:gamma@owner/adopter/agent-vault"]
    assert claimant.action == "blocked" and "conflict" in claimant.reasons
    assert "reserved name:agent-vault" in claimant.reasons and "reserved command:agent-vault" in claimant.reasons
    assert plan.items[ALPHA].action == "install"


def test_malformed_registration_reasons_keep_the_roster_error(fx: Fixture) -> None:
    fx.opt_in()
    tool(fx.source, "plugins/gamma", "gamma")
    write(fx.source / "plugins/gamma/scripts/service.yaml", TOOL.format(
        name="gamma", project="undeclared", commands="gamma", dependencies="",
    ))
    commit(fx.source)
    rows = supplementary_roster.plan(fx.harness, platform=fx.ctx.platform)["installables"]
    malformed = [row for row in cast("list[dict[str, object]]", rows) if row["state"] == "malformed"]
    assert len(malformed) == 1 and malformed[0]["error"]
    plan = supplementary.build_plan(fx.ctx, fx.harness, qualify=ready)
    item = plan.items[str(malformed[0]["id"])]
    assert item.action == "blocked" and item.reasons[:2] == ["malformed", malformed[0]["error"]]
    assert item.report()["reasons"] == item.reasons


def test_project_keys_are_scoped_to_their_source_repository(fx: Fixture, tmp_path: Path) -> None:
    fx.opt_in()
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", str(other))
    git(other, "remote", "add", "origin", "https://example.invalid/owner/other.git")
    write(other / ".github/plugin/marketplace.json", {
        "name": "other-local", "plugins": [{"name": "delta", "source": "./plugins/delta"}],
    })
    write(other / "plugins/delta/plugin.json", {"name": "delta"})
    write(other / "plugins/delta/scripts/service.yaml", TOOL.format(
        name="delta", project="alpha", commands="delta", dependencies="",
    ))
    write(other / "plugins/delta/app/pyproject.toml", '[project]\nname = "alpha"\nversion = "1.0"\n[project.scripts]\ndelta = "x:main"\n')
    write(other / "pyproject.toml", '[tool.copilot-extensions.python-projects]\nalpha = "plugins/delta/app"\n')
    commit(other)
    settings = json.loads((fx.harness / ".github/copilot/settings.json").read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["other-local"] = {"source": {"source": "directory", "path": str(other)}}
    settings["enabledPlugins"]["delta@other-local"] = True
    write(fx.harness / ".github/copilot/settings.json", settings)
    delta = "plugin:delta@owner/other/delta"
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[delta].action == "install"

    checkouts: list[Path] = []

    def produce(
        checkout: Path, commit: str, ref: str, projects: tuple[str, ...], output: Path, deadline: float,
    ) -> Mapping[str, Path]:
        checkouts.append(checkout)
        assert projects == ("alpha",)
        return {"alpha": output / "profiles" / "alpha" / "snapshot"}

    def export(
        snapshots: Mapping[str, Path], dependencies: Mapping[str, tuple[str, ...]], projects: Mapping[str, str],
        output: Path, deadline: float,
    ) -> Path:
        footprint = fx.export(snapshots, dependencies, projects, output, deadline)
        write(footprint / "apps" / "delta" / "application.json", fx.declaration("delta", git(other, "rev-parse", "HEAD")))
        return footprint

    code, report = install(
        fx.ctx, fx.harness, (), (ALPHA, delta), produce=produce, export=export,
        construct=fx.construct, qualify=ready, sleep=fx.sleeps.append,
    )
    assert code == supplementary.EXIT_OK, report
    assert sorted(checkouts) == sorted([fx.source, other])
    assert fx.projects == {"alpha": "alpha", "delta": "alpha"}
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, delta}


def test_stale_receipt_is_recovered_when_the_new_selection_qualifies(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    write(fx.source / "README.md", "update\n")
    commit(fx.source)
    # The update activated generation 2.0 but exited before replacing its receipt.
    fx.put_installed("alpha", fx.declaration("alpha"), version="2.0")
    fx.calls.clear()
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_OK and actions(report) == {ALPHA: "recover"}
    assert fx.calls == []
    receipt = supplementary.load_receipts(fx.ctx)[ALPHA]
    assert receipt["generation"] == "2.0" and receipt["source"]["commit"] == fx.commit
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[ALPHA].action == "reused"


def test_installed_dependencies_keep_their_root_binding_for_construction(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    fx.calls.clear()
    code, report = fx.install(BETA)
    assert code == supplementary.EXIT_OK and actions(report) == {ALPHA: "reused", BETA: "install"}
    assert fx.calls[:2] == ["produce:beta", "export:beta"]
    assert f"--app beta --root-binding ALPHA_ROOT={fx.ctx.apps_root / 'alpha'} --timeout" in fx.calls[2]


def test_which_resolves_installed_launchers_or_names_the_install_action(
    fx: Fixture, capsys: pytest.CaptureFixture[str],
) -> None:
    fx.opt_in()
    code, message = supplementary.which(fx.ctx, "alpha", fx.harness)
    assert code == 1 and f"worktree-manager supplementary install {ALPHA}" in message
    assert supplementary.which(fx.ctx, "nothing")[0] == 1
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    code, message = supplementary.which(fx.ctx, "alpha")
    assert code == 0 and Path(message).is_file()
    assert supplementary.main(["which", "alpha"], context=fx.ctx) == 0
    assert capsys.readouterr().out.strip() == message


@pytest.mark.parametrize("argv", [["plan", "--bogus"], ["bogus"], ["install", "--harness", "x", "--nope"], []])
def test_usage_errors_exit_2(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as raised:
        supplementary.main(argv)
    assert raised.value.code == 2


def test_cli_plan_and_status(fx: Fixture, capsys: pytest.CaptureFixture[str]) -> None:
    assert supplementary.main(["plan", "--harness", str(fx.harness), "--json"], context=fx.ctx) == 3
    report = json.loads(capsys.readouterr().out)
    assert actions(report) == {ALPHA: "blocked", BETA: "blocked"}
    fx.opt_in()
    assert supplementary.main(["plan", "--harness", str(fx.harness)], context=fx.ctx) == 0
    capsys.readouterr()
    assert supplementary.main(["status", "--json"], context=fx.ctx) == 0
    assert json.loads(capsys.readouterr().out)["installables"] == []


def test_end_to_end_through_real_application_construction(
    fx: Fixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if shutil.which("pwsh" if os.name == "nt" else "sh") is None:
        pytest.skip("application setup needs PowerShell 7 or a POSIX shell")
    monkeypatch.setenv("HOME", str(fx.home))
    monkeypatch.setenv("USERPROFILE", str(fx.home))
    monkeypatch.setenv("SUPPLEMENTARY_TEST_BIN", str(fx.home / ".local" / "bin"))
    fx.opt_in()

    def export(
        snapshots: Mapping[str, Path], dependencies: Mapping[str, tuple[str, ...]], projects: Mapping[str, str],
        output: Path, deadline: float,
    ) -> Path:
        fixture_footprint(output, fx.declaration("alpha"))
        return output

    code, report = install(
        fx.ctx, fx.harness, (), (ALPHA,), produce=fx.produce, export=export,
        qualify=ready, timeout=120.0,
    )
    assert code == supplementary.EXIT_OK, report
    assert report["result"] == "installed"
    receipt = supplementary.load_receipts(fx.ctx)[ALPHA]
    assert receipt["generation"] == "1.0" and receipt["root_environment"] == "ALPHA_ROOT"
    assert supplementary.which(fx.ctx, "alpha")[0] == 0
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[ALPHA].action == "reused"


def fixture_footprint(output: Path, declaration: dict[str, object]) -> None:
    """A prepared footprint whose real setup selects the slot and publishes a launcher."""
    write(output / "footprint.json", {
        "schema": "copilot-extensions.application-footprint", "version": 1,
        "apps": [{"name": "alpha", "version": "1.0", "dependencies": []}],
    })
    app = output / "apps" / "alpha"
    write(app / "application.json", declaration)
    write(app / "pyproject.toml", '[project]\nname = "alpha"\nversion = "1.0"\n')
    write(app / "uv.lock", "version = 1\n")
    write(app / "bin" / "setup.ps1", (
        "$ErrorActionPreference = 'Stop'\n"
        "if ($args -contains '--stage') { exit 0 }\n"
        "Set-Content -LiteralPath (Join-Path $env:ALPHA_ROOT 'current-version') -Value '1.0'\n"
        "New-Item -ItemType Directory -Force -Path $env:SUPPLEMENTARY_TEST_BIN | Out-Null\n"
        "Set-Content -LiteralPath (Join-Path $env:SUPPLEMENTARY_TEST_BIN 'alpha.cmd') -Value '@echo alpha'\n"
    ))
    write(app / "bin" / "setup.sh", (
        "#!/bin/sh\nset -eu\n"
        'if [ "${1:-}" = "--stage" ]; then exit 0; fi\n'
        'printf "1.0\\n" > "$ALPHA_ROOT/current-version"\n'
        'mkdir -p "$SUPPLEMENTARY_TEST_BIN"\n'
        'printf "#!/bin/sh\\n" > "$SUPPLEMENTARY_TEST_BIN/alpha"\n'
    ))



def test_installed_dependencies_are_inputs_not_reproduced_or_reactivated(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    fx.calls.clear()
    code, report = fx.install(BETA)
    assert code == supplementary.EXIT_OK, report
    assert actions(report) == {ALPHA: "reused", BETA: "install"}
    assert fx.calls[:2] == ["produce:beta", "export:beta"]
    assert "--app beta" in fx.calls[2] and "--app alpha" not in fx.calls[2]
    assert report["installed"] == [BETA]


def test_a_declaration_without_a_source_commit_does_not_qualify(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    unproven = {key: value for key, value in fx.declaration("alpha").items() if key != "construction"}
    unproven["construction"] = {"runtime_version": "1.0"}
    write(fx.ctx.apps_root / "alpha" / "versions" / "1.0" / "application.json", unproven)
    assert ready(fx.ctx, "alpha", ("alpha",), fx.commit) == "selected generation does not record its source commit"
    assert supplementary.build_plan(fx.ctx, fx.harness, qualify=ready).items[ALPHA].action == "install"
    rows = cast("list[dict[str, object]]", supplementary.status(fx.ctx, qualify=ready)["installables"])
    assert rows[0]["qualified"] is False and "source commit" in str(rows[0]["reason"])


@pytest.mark.parametrize("receipt", [True, False])
def test_a_legacy_selector_refuses_before_reuse_or_recovery(fx: Fixture, receipt: bool) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    if not receipt:
        fx.ctx.receipts_path.unlink()
    write(fx.home / ".copilot-extensions" / "install-footprint", "legacy\n")
    before = tree(fx.home)
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_BLOCKED
    assert actions(report) == {ALPHA: "blocked"}
    assert any("install-footprint" in reason for reason in reasons(report, ALPHA))
    assert tree(fx.home) == before


def test_a_dependency_cycle_is_a_blocked_plan_not_a_crash(fx: Fixture) -> None:
    fx.opt_in()
    tool(fx.source, "plugins/alpha", "alpha", deps=BETA)
    commit(fx.source)
    code, report = fx.install()
    assert code == supplementary.EXIT_BLOCKED
    assert actions(report) == {ALPHA: "blocked", BETA: "blocked"}
    assert "dependency-cycle" in reasons(report, ALPHA)
    assert fx.calls == []
    assert supplementary.main(["install", "--harness", str(fx.harness)], context=fx.ctx) == 3


def test_stage_never_writes_a_recovered_receipt(fx: Fixture) -> None:
    fx.opt_in()
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    fx.ctx.receipts_path.unlink()
    code, report = fx.install(ALPHA, stage=True)
    assert code == supplementary.EXIT_OK and actions(report) == {ALPHA: "recover"}
    assert not fx.ctx.receipts_path.exists()


def test_concurrently_recorded_receipts_are_merged_not_lost(fx: Fixture) -> None:
    fx.opt_in()
    other = {"id": "repository:owner/other/tool", "name": "tool", "commands": ["tool"]}
    fx.during_construct.append(lambda: supplementary._merge_receipts(fx.ctx, {str(other["id"]): other}))
    assert fx.install(ALPHA)[0] == supplementary.EXIT_OK
    assert set(supplementary.load_receipts(fx.ctx)) == {ALPHA, "repository:owner/other/tool"}

    clash = {"id": "repository:owner/other/beta", "name": "beta", "commands": ["beta"]}
    fx.during_construct[:] = [lambda: supplementary._merge_receipts(fx.ctx, {str(clash["id"]): clash})]
    with pytest.raises(ValueError, match="concurrently recorded"):
        fx.install(BETA)
    assert BETA not in supplementary.load_receipts(fx.ctx)


def test_an_activation_that_does_not_qualify_reports_incomplete_without_a_receipt(fx: Fixture) -> None:
    fx.opt_in()
    fx.launchers = False
    code, report = fx.install(ALPHA)
    assert code == supplementary.EXIT_FAILED
    assert report["result"] == "incomplete" and "launcher missing for alpha" in str(report["error"])
    assert not fx.ctx.receipts_path.exists()
