from __future__ import annotations

import json
from pathlib import Path
import subprocess
from typing import cast

import pytest
from agent_procutil import no_window_kwargs

from worktree_manager.supplementary_roster import main, parse_registration, plan, Malformed

TOOL = """name: {name}
type: tool
extensions:
  installable:
    version: 1
    project: {project}
    commands: [{commands}]
    dependencies: [{dependencies}]
"""


def write(path: Path, text: str | object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if isinstance(text, str) else json.dumps(text), encoding="utf-8")


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True, timeout=60, **no_window_kwargs())


def commit(root: Path) -> None:
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "fixture")
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def tool(root: Path, base: str, name: str, *, project: str | None = None, deps: str = "") -> None:
    project = project or name
    write(root / base / "scripts/service.yaml", TOOL.format(name=name, project=project, commands=name, dependencies=deps))
    write(root / base / "app/pyproject.toml", f'[project]\nname = "{project}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\n')


@pytest.fixture
def adopter(tmp_path: Path) -> tuple[Path, Path]:
    """A harness worktree enabling plugins from a local adopter marketplace with one tool each."""
    harness, source = tmp_path / "harness", tmp_path / "adopter"
    git(tmp_path, "init", "-q", str(source))
    git(source, "remote", "add", "origin", "https://example.invalid/owner/adopter.git")
    names = ("alpha", "beta", "gamma")
    write(source / ".github/plugin/marketplace.json", {
        "name": "adopter-local", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in names],
    })
    projects = []
    for name in names:
        write(source / "plugins" / name / "plugin.json", {"name": name})
        projects.append(f'{name} = "plugins/{name}/app"')
    tool(source, "plugins/alpha", "alpha")
    tool(source, "plugins/beta", "beta", deps="plugin:alpha@owner/adopter/alpha")
    write(source / "pyproject.toml", "[tool.copilot-extensions.python-projects]\n" + "\n".join(projects) + "\n")
    commit(source)
    write(harness / ".github/copilot/settings.json", {
        "extraKnownMarketplaces": {
            "adopter-local": {"source": {"source": "directory", "path": str(source)}},
            "copilot-extensions": {"source": {"source": "github", "repo": "owner/suite"}},
            "remote-market": {"source": {"source": "github", "repo": "owner/remote"}},
        },
        "enabledPlugins": {
            "alpha@adopter-local": True, "beta@adopter-local": True, "gamma@adopter-local": True,
            "worktree-manager@copilot-extensions": True, "builtin-tool": True,
        },
    })
    return harness, source


def by_id(result: dict[str, object]) -> dict[str, dict[str, object]]:
    rows = cast("list[dict[str, object]]", result["installables"])
    return {str(row["id"]): row for row in rows}


def test_composed_selection_and_committed_bytes(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    # Live, uncommitted edits never change what is planned.
    write(source / "plugins/gamma/scripts/service.yaml", TOOL.format(name="gamma", project="gamma", commands="gamma", dependencies=""))
    (source / "plugins/alpha/plugin.json").unlink()
    write(source / ".github/plugin/marketplace.json", {"name": "adopter-local", "plugins": []})
    result = plan(harness, platform="linux")
    assert result["complete"] is True
    assert result["required"] == ["plugin:alpha@owner/adopter/alpha", "plugin:beta@owner/adopter/beta"]
    rows = by_id(result)
    alpha = rows["plugin:alpha@owner/adopter/alpha"]
    assert alpha["source"]["registration"] == "plugins/alpha/scripts/service.yaml"  # type: ignore[index]
    assert alpha["source"]["repository"] == "owner/adopter"  # type: ignore[index]
    sources = result["sources"]
    assert sources["worktree-manager@copilot-extensions"]["state"] == "suite-owned"  # type: ignore[index]
    assert sources["gamma@adopter-local"]["installables"] == 0  # type: ignore[index]

    # A local disable in the composed selection wins and cascades to dependents.
    write(harness / ".github/copilot/settings.local.json", {"enabledPlugins": {"alpha@adopter-local": False}})
    rows = by_id(plan(harness, platform="linux"))
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "disabled"
    assert rows["plugin:beta@owner/adopter/beta"]["state"] == "missing-dependency"


def test_remote_non_suite_source_is_unresolved_not_removed(adopter: tuple[Path, Path]) -> None:
    harness, _ = adopter
    write(harness / ".github/copilot/settings.local.json", {"enabledPlugins": {"other@remote-market": True}})
    result = plan(harness, platform="linux")
    assert result["complete"] is False
    assert result["unresolved"] == ["other@remote-market"]
    assert len(result["required"]) == 2  # type: ignore[arg-type]
    write(harness / ".github/copilot/settings.local.json", {"enabledPlugins": {"other@remote-market": False}})
    assert plan(harness, platform="linux")["complete"] is True


def test_conflicts_platform_and_cycles(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma", deps="plugin:beta@owner/adopter/beta")
    write(source / "plugins/alpha/scripts/service.yaml", TOOL.format(
        name="alpha", project="alpha", commands="alpha", dependencies="plugin:gamma@owner/adopter/gamma",
    ))
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert {row["state"] for row in rows.values()} == {"dependency-cycle"}
    rows = by_id(plan(harness, platform="linux", reserved_commands=["alpha"]))
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "conflict"
    assert rows["plugin:gamma@owner/adopter/gamma"]["state"] == "missing-dependency"
    write(source / "plugins/alpha/scripts/service.yaml", TOOL.format(
        name="alpha", project="alpha", commands="alpha", dependencies="",
    ) + "    platforms: [windows]\n")
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "not-applicable"


def test_platform_exclusive_variants_sharing_a_command_do_not_conflict(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma")
    variant = TOOL.format(name="{name}", project="{name}", commands="{name}, shared", dependencies="") + "    platforms: [{os}]\n"
    write(source / "plugins/alpha/scripts/service.yaml", variant.format(name="alpha", os="linux"))
    write(source / "plugins/gamma/scripts/service.yaml", variant.format(name="gamma", os="windows"))
    for name in ("alpha", "gamma"):
        write(source / f"plugins/{name}/app/pyproject.toml", f'[project]\nname = "{name}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\nshared = "x:main"\n')
    commit(source)
    alpha, beta, gamma = (f"plugin:{n}@owner/adopter/{n}" for n in ("alpha", "beta", "gamma"))
    rows = by_id(plan(harness, platform="linux"))
    assert (rows[alpha]["state"], rows[beta]["state"], rows[gamma]["state"]) == ("required", "required", "not-applicable")
    assert "conflicts" not in rows[alpha]
    rows = by_id(plan(harness, platform="windows"))
    assert (rows[alpha]["state"], rows[gamma]["state"]) == ("not-applicable", "required")
    assert "conflicts" not in rows[gamma]
    # Both applicable here: the same shared command is a conflict for both.
    write(source / "plugins/gamma/scripts/service.yaml", variant.format(name="gamma", os="linux"))
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert (rows[alpha]["state"], rows[gamma]["state"]) == ("conflict", "conflict")


def test_cycle_rejection_cascades_to_dependents(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/scripts/service.yaml", TOOL.format(
        name="alpha", project="alpha", commands="alpha", dependencies="plugin:beta@owner/adopter/beta",
    ))
    tool(source, "plugins/gamma", "gamma", deps="plugin:alpha@owner/adopter/alpha")
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "dependency-cycle"
    assert rows["plugin:beta@owner/adopter/beta"]["state"] == "dependency-cycle"
    assert rows["plugin:gamma@owner/adopter/gamma"]["state"] == "missing-dependency"


def test_malformed_platforms_do_not_hide_peers(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma")
    service = source / "plugins/gamma/scripts/service.yaml"
    service.write_text(service.read_text(encoding="utf-8") + "    platforms: [[linux]]\n", encoding="utf-8")
    commit(source)
    result = plan(harness, platform="linux")
    assert result["required"] == ["plugin:alpha@owner/adopter/alpha", "plugin:beta@owner/adopter/beta"]
    assert by_id(result)["gamma@adopter-local"]["state"] == "malformed"


def test_repository_root_plugin(adopter: tuple[Path, Path], tmp_path: Path) -> None:
    harness, _ = adopter
    solo = tmp_path / "solo"
    git(tmp_path, "init", "-q", str(solo))
    git(solo, "remote", "add", "origin", "https://example.invalid/owner/solo.git")
    write(solo / ".github/plugin/marketplace.json", {"name": "solo-local", "plugins": [{"name": "solo", "source": "./"}]})
    write(solo / "plugin.json", {"name": "solo"})
    tool(solo, "", "solo")
    write(solo / "pyproject.toml", '[tool.copilot-extensions.python-projects]\nsolo = "app"\n')
    commit(solo)
    settings = harness / ".github/copilot/settings.local.json"
    write(settings, {
        "extraKnownMarketplaces": {"solo-local": {"source": {"source": "directory", "path": str(solo)}}},
        "enabledPlugins": {"solo@solo-local": True},
    })
    rows = by_id(plan(harness, platform="linux"))
    assert rows["plugin:solo@owner/solo/solo"]["state"] == "required"
    assert rows["plugin:solo@owner/solo/solo"]["project_path"] == "app"


def test_linked_registration_is_malformed_not_absent(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    blob = subprocess.run(
        ["git", "-C", str(source), "hash-object", "-w", "--stdin"], input=b"../../alpha/scripts/service.yaml",
        capture_output=True, check=True, timeout=60, **no_window_kwargs(),
    ).stdout.decode().strip()
    git(source, "update-index", "--add", "--cacheinfo", f"120000,{blob},plugins/gamma/scripts/service.yaml")
    git(source, "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "link")
    git(source, "update-ref", "refs/remotes/origin/main", "HEAD")
    result = plan(harness, platform="linux")
    assert result["complete"] is False
    assert by_id(result)["gamma@adopter-local"]["state"] == "malformed"


def test_inherited_git_selectors_are_ignored(adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    harness, _ = adopter
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    assert len(plan(harness, platform="linux")["required"]) == 2  # type: ignore[arg-type]


def test_first_party_names_are_reserved_commands(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/scripts/service.yaml", TOOL.format(
        name="alpha", project="alpha", commands="alpha, agent-index", dependencies="",
    ))
    write(source / "plugins/alpha/app/pyproject.toml", (
        '[project]\nname = "alpha"\nversion = "1.0"\n[project.scripts]\nalpha = "x:main"\nagent-index = "x:index"\n'
    ))
    commit(source)
    rows = by_id(plan(harness, platform="linux", first_party=["agent-index"]))
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "conflict"


def test_first_party_providers_resolve_and_stay_reserved(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma", deps="first-party:agent-index")
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["plugin:gamma@owner/adopter/gamma"]["state"] == "missing-dependency"
    rows = by_id(plan(harness, platform="linux", first_party=["agent-index", "alpha"]))
    assert rows["plugin:gamma@owner/adopter/gamma"]["state"] == "required"
    assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "conflict"


def test_repository_manifest_and_malformed_peers(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "tools/svc", "svc")
    tool(source, "tools/bad", "bad")
    write(source / "tools/bad/scripts/service.yaml", TOOL.format(name="bad", project="bad", commands="bad", dependencies="") + "    extra: 1\n")
    projects = (source / "pyproject.toml").read_text(encoding="utf-8")
    write(source / "pyproject.toml", projects + 'svc = "tools/svc/app"\nbad = "tools/bad/app"\n')
    write(source / ".copilot-extensions/worktree-manager/installables.yaml", (
        "schema: copilot-extensions.repository-installables\nversion: 1\nregistrations:\n"
        "  - tools/svc/scripts/service.yaml\n  - tools/bad/scripts/service.yaml\n"
    ))
    commit(source)
    result = plan(harness, (source,), platform="windows")
    rows = by_id(result)
    assert rows["repository:owner/adopter/svc"]["state"] == "required"
    assert rows["repository:owner/adopter:tools/bad/scripts/service.yaml"]["state"] == "malformed"
    assert result["complete"] is False
    assert len(result["required"]) == 3  # type: ignore[arg-type]


def test_project_must_match_entry_points_and_plugin(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/app/pyproject.toml", '[project]\nname = "alpha"\n[project.scripts]\nother = "x:main"\n')
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["alpha@adopter-local"]["state"] == "malformed"
    assert "entry points" in rows["alpha@adopter-local"]["error"]  # type: ignore[operator]


@pytest.mark.parametrize("text, message", [
    ("name: x\nextensions:\n  installable: {version: 2, project: x, commands: [x]}\n", "version"),
    ("name: x\nextensions:\n  installable: {version: 1, project: x, commands: [y]}\n", "include"),
    ("name: x\nextensions:\n  installable: {version: 1, project: x, commands: [x], dependencies: [x]}\n", "qualified"),
    ("name: x\nextensions:\n  installable: {version: 1, project: x, commands: [x], platforms: [beos]}\n", "platforms"),
])
def test_strict_parser(text: str, message: str) -> None:
    assert parse_registration(b"name: x\ntype: service\n") is None
    with pytest.raises(Malformed, match=message):
        parse_registration(text.encode())


def test_cli_exit_codes(adopter: tuple[Path, Path], capsys: pytest.CaptureFixture[str]) -> None:
    harness, _ = adopter
    assert main(["--harness", str(harness), "--platform", "linux"]) == 0
    assert json.loads(capsys.readouterr().out)["complete"] is True
    (harness / ".github/copilot/settings.json").write_text("{", encoding="utf-8")
    assert main(["--harness", str(harness)]) == 1
    assert "indeterminate" in capsys.readouterr().err


def test_an_unavailable_source_blocks_only_its_dependency_closure(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma", deps="plugin:other@owner/remote/other")
    commit(source)
    write(harness / ".github/copilot/settings.local.json", {"enabledPlugins": {"other@remote-market": True}})
    result = plan(harness, platform="linux")
    rows = by_id(result)
    assert result["complete"] is False and result["unresolved"] == ["other@remote-market"]
    # Unrelated rows keep their own verdict; only the closure that touches the source is attributed.
    assert result["required"] == ["plugin:alpha@owner/adopter/alpha", "plugin:beta@owner/adopter/beta"]
    assert "unresolved_sources" not in rows["plugin:alpha@owner/adopter/alpha"]
    gamma = rows["plugin:gamma@owner/adopter/gamma"]
    assert gamma["state"] == "missing-dependency" and gamma["unresolved_sources"] == ["other@remote-market"]


def test_unresolved_sources_propagate_through_dependents(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma")
    tool(source, "plugins/alpha", "alpha", deps="plugin:gamma@owner/adopter/gamma")
    write(source / "plugins/gamma/app/pyproject.toml", '[project]\nname = "gamma"\n[project.scripts]\ngamma = "x:main"\n')
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["gamma@adopter-local"]["state"] == "malformed"
    for identity in ("plugin:alpha@owner/adopter/alpha", "plugin:beta@owner/adopter/beta"):
        assert rows[identity]["state"] == "missing-dependency"
        assert rows[identity]["unresolved_sources"] == ["gamma@adopter-local"]


def _git_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    from worktree_manager import supplementary_committed

    supplementary_committed.clear()
    calls: list[list[str]] = []
    real = subprocess.run

    def counting(cmd: list[str], *args: object, **kwargs: object) -> object:
        if cmd and Path(str(cmd[0])).stem == "git":
            calls.append([str(part) for part in cmd])
        return real(cmd, *args, **kwargs)  # type: ignore[call-overload]

    monkeypatch.setattr(subprocess, "run", counting)
    return calls


def _many_plugins(source: Path, harness: Path, count: int) -> None:
    names = [f"tool{index}" for index in range(count)]
    write(source / ".github/plugin/marketplace.json", {
        "name": "adopter-local", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in names],
    })
    for name in names:
        write(source / "plugins" / name / "plugin.json", {"name": name})
        tool(source, f"plugins/{name}", name)
        for extra in range(5):
            write(source / "plugins" / name / f"docs/{extra}.md", "filler\n")
    write(source / "pyproject.toml", "[tool.copilot-extensions.python-projects]\n" + "".join(
        f'{name} = "plugins/{name}/app"\n' for name in names
    ))
    commit(source)
    settings = json.loads((harness / ".github/copilot/settings.json").read_text(encoding="utf-8"))
    settings["enabledPlugins"] = {f"{name}@adopter-local": True for name in names}
    write(harness / ".github/copilot/settings.json", settings)


def test_committed_reads_use_a_constant_number_of_git_processes(
    adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, source = adopter
    counts = []
    for count in (2, 12):
        _many_plugins(source, harness, count)
        calls = _git_calls(monkeypatch)
        result = plan(harness, platform="linux")
        assert len(result["required"]) == count  # type: ignore[arg-type]
        counts.append(len(calls))
        assert not any("show" in call for call in calls)
    # Reads batch per pinned commit: the count does not grow with plugins, files or registrations.
    assert counts[0] == counts[1] and counts[1] <= 12
    # A second plan of the same commits in one process re-pins the source but rereads nothing.
    calls = _git_calls(monkeypatch)
    plan(harness, platform="linux")
    first = len(calls)
    plan(harness, platform="linux")
    assert len(calls) - first < first


@pytest.mark.parametrize("pyproject, manifest, reason", [
    ('[project]\nname = "alpha"\n', None, "static [project].version"),
    ('[project]\nname = "alpha-dist"\nversion = "1.0"\n', None, "must equal its python-projects key"),
    ('[project]\nname = "x"\nversion = "1.0"\n', {"name": "other", "version": "1.0"}, "plugin.json name 'other'"),
    ('[project]\nname = "x"\nversion = "1.0"\n', {"name": "alpha", "version": "1.0.0"}, "version '1.0.0' must equal"),
    ('[project]\nname = "x"\nversion = "1.0"\n', {"name": "alpha", "version": "1.0"}, None),
    ('[project]\nname = "alpha"\nversion = "1.0"\n[build-system]\nrequires = ["uv_build>=0.8"]\n'
     'build-backend = "uv_build"\n', None, "unsupported build backend 'uv_build'"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n[build-system]\nrequires = ["setuptools", "setuptools-scm"]\n'
     'build-backend = "setuptools.build_meta"\n', None, "not in the locked build toolchain"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n[build-system]\nrequires = ["setuptools>=68", "wheel"]\n'
     'build-backend = "setuptools.build_meta"\n', None, None),
])
def test_producer_project_requirements_are_planned(
    adopter: tuple[Path, Path], pyproject: str, manifest: dict[str, str] | None, reason: str | None,
) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/app/pyproject.toml", pyproject + '[project.scripts]\nalpha = "x:main"\n'
          if "[build-system]" not in pyproject else pyproject.replace(
              "[build-system]", '[project.scripts]\nalpha = "x:main"\n[build-system]'))
    if manifest is not None:
        write(source / "plugins/alpha/app/plugin.json", manifest)
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    if reason is None:
        assert rows["plugin:alpha@owner/adopter/alpha"]["state"] == "required"
        return
    assert rows["alpha@adopter-local"]["state"] == "malformed"
    assert reason in str(rows["alpha@adopter-local"]["error"])


@pytest.mark.parametrize("table, reason", [
    ('alpha = "plugins/alpha/app"\nbeta = "plugins/alpha/app"\n', "aliases another project's directory"),
    ('alpha = "libs/alpha"\n', "libs directory"),
    ('Alpha = "plugins/alpha/app"\n', "not an ordinary project name"),
])
def test_an_invalid_projects_table_is_malformed(adopter: tuple[Path, Path], table: str, reason: str) -> None:
    harness, source = adopter
    write(source / "pyproject.toml", "[tool.copilot-extensions.python-projects]\n" + table)
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows["alpha@adopter-local"]["state"] == "malformed"
    assert reason in str(rows["alpha@adopter-local"]["error"])


def test_a_suite_component_project_key_is_malformed(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "plugins/alpha", "alpha", project="worktree-manager")
    write(source / "pyproject.toml", '[tool.copilot-extensions.python-projects]\nworktree-manager = "plugins/alpha/app"\n')
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert "reserved for a suite component" in str(rows["alpha@adopter-local"]["error"])


def test_mirrored_producer_rules_match_the_producer() -> None:
    import ast

    from worktree_manager import supplementary_project_rules as rules

    tools = Path(__file__).resolve().parents[2] / "tools"

    def constant(path: Path, name: str) -> list[str]:
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            targets: list[ast.expr] = []
            value: ast.expr | None = None
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            if value is not None and any(isinstance(target, ast.Name) and target.id == name for target in targets):
                return [str(item) for item in ast.literal_eval(value)]
        raise AssertionError(f"{name} not found in {path}")

    assert tuple(constant(tools / "build_toolchain_lock.py", "_LOCKED_TOOLCHAIN_PACKAGES")) == rules.LOCKED_TOOLCHAIN
    assert frozenset(constant(tools / "standalone_python_artifacts.py", "COMPONENTS")) == rules.SUITE_COMPONENTS