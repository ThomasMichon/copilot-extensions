"""Adopter-controlled bytes of any shape yield a malformed row, never an aborted plan."""
from __future__ import annotations

import json
from pathlib import Path
from typing import cast

import pytest
from test_supplementary_roster import _git_calls, adopter, by_id, commit, git, tool, write

from worktree_manager import supplementary_project_rules as rules
from worktree_manager.supplementary_roster import plan

__all__ = ["adopter"]  # the shared fixture, re-exported for pytest

ALPHA_ROW = "alpha@adopter-local"
BETA = "plugin:beta@owner/adopter/beta"
SCRIPTS = '[project.scripts]\nalpha = "x:main"\n'
DEEP_TOML = "deep = " + "[" * 3000 + "]" * 3000 + "\n"


def _planned_malformed(harness: Path, reason: str, row: str = ALPHA_ROW) -> None:
    rows = by_id(plan(harness, platform="linux"))
    assert rows[row]["state"] == "malformed", rows[row]
    assert reason in str(rows[row]["error"])
    # The peer that depends on it is blocked by its own verdict, not by an aborted plan.
    assert rows[BETA]["state"] == "missing-dependency"


@pytest.mark.parametrize("pyproject, reason", [
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS + '[build-system]\nbuild-backend = []\n',
     "build-backend is not a string"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS + '[build-system]\nbuild-backend = {a = 1}\n',
     "build-backend is not a string"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS + '[build-system]\nrequires = "setuptools"\n',
     "requires is not a list of strings"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS + '[build-system]\nrequires = [1]\n',
     "requires is not a list of strings"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS
     + '[build-system]\nrequires = ["setuptools @ https://example.invalid/setuptools.whl"]\n', "direct URL reference"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS + '[build-system]\nrequires = ["setuptools[core]"]\n',
     "requests extra(s) core"),
    ('build-system = "setuptools"\n[project]\nname = "alpha"\nversion = "1.0"\n' + SCRIPTS,
     "[build-system] is not a table"),
    ('[project]\nname = "alpha"\nversion = 1\n' + SCRIPTS, "static [project].version"),
    ('[project]\nname = 1\nversion = "1.0"\n' + SCRIPTS, "non-string name"),
    ('[project]\nname = "alpha"\nversion = "1.0"\n[project.scripts]\nalpha = 1\n', "must be non-empty strings"),
    ('project = "alpha"\n', "no readable entry points"),
    (DEEP_TOML, ""),
])
def test_wrong_typed_project_values_are_malformed(adopter: tuple[Path, Path], pyproject: str, reason: str) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/app/pyproject.toml", pyproject)
    commit(source)
    _planned_malformed(harness, reason)


@pytest.mark.parametrize("manifest, reason", [
    ('{"name": 1, "version": "1.0"}', "plugin.json name 1"),
    ('{"name": "alpha", "version": 1}', "plugin.json version 1 must equal"),
    ('{"name": "alpha", "version": "1.0", "name": "alpha"}', "not a JSON object"),
    ("[" * 100_000 + "]" * 100_000, ""),
])
def test_wrong_typed_project_plugin_manifest_is_malformed(
    adopter: tuple[Path, Path], manifest: str, reason: str,
) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/app/plugin.json", manifest)
    commit(source)
    _planned_malformed(harness, reason)


VALID = "name: alpha\nextensions:\n  installable:\n    version: 1\n    project: alpha\n    commands: [alpha]\n"


@pytest.mark.parametrize("registration, reason", [
    (VALID.replace("version: 1", "version: true"), "unsupported installable version"),
    (VALID.replace("version: 1", "version: 1.0"), "unsupported installable version"),
    (VALID.replace("[alpha]", "alpha"), "commands must be a list"),
    (VALID + "    dependencies: [1]\n", "dependencies must be qualified"),
    (VALID + "    dependencies: plugin:x@y/z\n", "dependencies must be qualified"),
    (VALID + "    platforms: [1]\n", "platforms must be"),
    (VALID + "    platforms: linux\n", "platforms must be"),
    (VALID.replace("project: alpha", "project: [alpha]"), "installable project must be"),
    ("name: alpha\nextensions: [installable]\n", "extensions.installable must be a mapping"),
    ("name: alpha\nextensions:\n  installable: [1]\n", "extensions.installable must be a mapping"),
    (VALID.replace("name: alpha", "name: 1"), "registration name must be"),
    (VALID + "    ? [a, b]\n    : 1\n", "not valid YAML"),
    # PyYAML's constructor raises a plain ValueError for an impossible timestamp.
    ("created: 2026-99-99\n" + VALID, "not valid YAML (ValueError)"),
    ("[" * 5000 + "]" * 5000, ""),
    ("- " * 5000 + "x\n", ""),
    ("k: " + "[" * 5000 + "]" * 5000 + "\n", ""),
])
def test_wrong_typed_registration_values_are_malformed(
    adopter: tuple[Path, Path], registration: str, reason: str,
) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/scripts/service.yaml", registration)
    commit(source)
    _planned_malformed(harness, reason)


@pytest.mark.parametrize("root, reason", [
    ("[tool]\ncopilot-extensions = 1\n", "python-projects declaration is invalid"),
    ("[tool.copilot-extensions]\npython-projects = []\n", "python-projects declaration is invalid"),
    ('[tool.copilot-extensions.python-projects]\nalpha = 1\nbeta = "plugins/beta/app"\n', "contained relative directory"),
    ("[tool.copilot-extensions.python-projects]\n" + DEEP_TOML, "python-projects declaration is invalid"),
])
def test_wrong_typed_root_project_table_is_malformed(adopter: tuple[Path, Path], root: str, reason: str) -> None:
    harness, source = adopter
    write(source / "pyproject.toml", root)
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    assert rows[ALPHA_ROW]["state"] == "malformed" and reason in str(rows[ALPHA_ROW]["error"])


@pytest.mark.parametrize("version", ["true", "1.0", "'1'"])
def test_a_repository_manifest_version_must_be_the_integer_one(adopter: tuple[Path, Path], version: str) -> None:
    harness, source = adopter
    write(source / ".copilot-extensions/worktree-manager/installables.yaml", (
        f"schema: copilot-extensions.repository-installables\nversion: {version}\nregistrations: []\n"
    ))
    commit(source)
    result = plan(harness, (source,), platform="linux")
    outcome = result["sources"]["repository:owner/adopter"]  # type: ignore[index]
    assert outcome["state"] == "malformed" and "not schema v1" in outcome["error"]
    assert result["complete"] is False


def test_an_unanticipated_shape_is_isolated_to_its_registration(
    adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness, _source = adopter
    real = rules.project_violation

    def failing(key: str, *args: object, **kwargs: object) -> str | None:
        if key == "alpha":
            raise TypeError("unhashable type: 'list'")
        return real(key, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(rules, "project_violation", failing)
    rows = by_id(plan(harness, platform="linux"))
    assert rows[ALPHA_ROW]["state"] == "malformed"
    assert "could not be evaluated: TypeError" in str(rows[ALPHA_ROW]["error"])
    assert rows[BETA]["state"] == "missing-dependency"


def _sources(tmp_path: Path, harness: Path, count: int, plugins: int) -> None:
    """``count`` separate repositories, each a local marketplace hosting ``plugins`` tools."""
    marketplaces: dict[str, object] = {}
    enabled: dict[str, object] = {}
    for index in range(count):
        source = tmp_path / f"source{index}"
        git(tmp_path, "init", "-q", str(source))
        git(source, "remote", "add", "origin", f"https://example.invalid/owner/source{index}.git")
        names = [f"s{index}-tool{number}" for number in range(plugins)]
        write(source / ".github/plugin/marketplace.json", {
            "name": f"market{index}", "plugins": [{"name": name, "source": f"./plugins/{name}"} for name in names],
        })
        for name in names:
            write(source / "plugins" / name / "plugin.json", {"name": name})
            tool(source, f"plugins/{name}", name)
            enabled[f"{name}@market{index}"] = True
        write(source / "pyproject.toml", "[tool.copilot-extensions.python-projects]\n" + "".join(
            f'{name} = "plugins/{name}/app"\n' for name in names
        ))
        commit(source)
        marketplaces[f"market{index}"] = {"source": {"source": "directory", "path": str(source)}}
    write(harness / ".github/copilot/settings.json", {"extraKnownMarketplaces": marketplaces, "enabledPlugins": enabled})


def test_readers_outlive_the_bounded_cache_for_the_whole_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import supplementary_committed

    assert supplementary_committed._CACHED_COMMITS < 10
    harness = tmp_path / "harness"
    _sources(tmp_path, harness, 10, 2)
    calls = _git_calls(monkeypatch)
    result = plan(harness, platform="linux")
    assert len(result["required"]) == 20  # type: ignore[arg-type]
    per_root: dict[str, dict[str, int]] = {}
    for call in calls:
        verb = next((part for part in call[3:] if part in {"ls-tree", "cat-file"}), None)
        if verb is not None:
            counts = per_root.setdefault(call[2], {})
            counts[verb] = counts.get(verb, 0) + 1
    # One listing and one blob batch per planning phase and repository, never one per file.
    assert len(per_root) == 10
    assert all(counts.get("ls-tree", 0) <= 3 and counts.get("cat-file", 0) <= 3 for counts in per_root.values())
    assert len(calls) <= 10 * 10


def test_registration_templates_stay_valid(adopter: tuple[Path, Path]) -> None:
    # Guard the parametrized edits above: the unedited template plans as required.
    harness, source = adopter
    write(source / "plugins/alpha/scripts/service.yaml", VALID)
    commit(source)
    assert by_id(plan(harness, platform="linux"))["plugin:alpha@owner/adopter/alpha"]["state"] == "required"


UNSAFE = ["x\0y", "x\ny", "x\ry", "x\ty", "x\x7fy", "x\x85y", "x\ud800y", "x\udfff", "-x", "x/-y", "/x", "C:/x", "x//y", "x/./y", "x/../y", ""]


@pytest.mark.parametrize("path", UNSAFE)
def test_unsafe_paths_never_reach_git(adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    from worktree_manager import supplementary_committed as committed

    _harness, source = adopter
    assert committed.path_violation(path) is not None
    head = committed.run_git(source, "rev-parse", "HEAD").stdout.decode().strip()
    calls = _git_calls(monkeypatch)
    reader = committed.reader(source, head)
    reader.prefetch([path])
    assert calls == []
    if path:
        with pytest.raises(committed.UnsafePath):
            reader.show(path)
    assert calls == []
    assert committed.path_violation("plugins/alpha/.github/plugin.json") is None


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("field, value", [
    ("source", "./plugins/x\0y"), ("source", "./plugins/x\ny"), ("source", "./-x"),
    ("pluginRoot", "plugins\0"), ("pluginRoot", "-plugins"),
    ("source", "./plugins/x\ud800y"), ("source", "./plugins/x\ty"), ("pluginRoot", "plugins\udc80"),
])
def test_an_unsafe_catalog_path_is_isolated_to_its_selection(
    adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, field: str, value: str,
) -> None:
    harness, _source = adopter
    bad = tmp_path / "bad"
    git(tmp_path, "init", "-q", str(bad))
    git(bad, "remote", "add", "origin", "https://example.invalid/owner/bad.git")
    entry = {"name": "bad", "source": value if field == "source" else "./bad"}
    catalog: dict[str, object] = {"name": "bad-local", "plugins": [entry]}
    if field == "pluginRoot":
        catalog["metadata"] = {"pluginRoot": value}
    write(bad / ".github/plugin/marketplace.json", catalog)
    commit(bad)
    settings_path = harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["bad-local"] = {"source": {"source": "directory", "path": str(bad)}}
    settings["enabledPlugins"]["bad@bad-local"] = enabled
    write(settings_path, settings)
    calls = _git_calls(monkeypatch)
    result = plan(harness, platform="linux")
    outcome = result["sources"]["bad@bad-local"]  # type: ignore[index]
    assert outcome["state"] == ("source-unavailable" if enabled else "disabled")
    assert "plugin" in str(outcome["error"])
    assert by_id(result)["plugin:alpha@owner/adopter/alpha"]["state"] == "required"
    assert not any(value.strip("./") in part for call in calls for part in call[3:])


def test_a_project_validation_failure_keeps_the_parsed_registration(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/app/pyproject.toml", '[project]\nname = "alpha"\n' + SCRIPTS)
    commit(source)
    row = by_id(plan(harness, platform="linux"))[ALPHA_ROW]
    assert row["state"] == "malformed" and "static [project].version" in str(row["error"])
    assert row["name"] == "alpha" and row["commands"] == ["alpha"] and row["project"] == "alpha"

SHARED = "name: alpha\nextensions:\n  installable:\n    version: 1\n    project: alpha\n    commands: [alpha, shared]\n"
GAMMA = "plugin:gamma@owner/adopter/gamma"


@pytest.mark.parametrize("invalid, reason", [
    ("    dependencies: [1]\n", "dependencies must be qualified"),
    ("    platforms: [beos]\n", "platforms must be"),
    ("    extra: 1\n", "unknown installable fields: extra"),
    ("    dependencies: [1]\n    platforms: linux\n", "dependencies must be qualified"),
])
def test_an_invalid_field_keeps_the_registrations_valid_claims(
    adopter: tuple[Path, Path], invalid: str, reason: str,
) -> None:
    harness, source = adopter
    write(source / "plugins/alpha/scripts/service.yaml", SHARED + invalid)
    write(source / "plugins/alpha/app/pyproject.toml", (
        '[project]\nname = "alpha"\nversion = "1.0"\n[project.scripts]\nalpha = "x:main"\nshared = "x:main"\n'
    ))
    tool(source, "plugins/gamma", "gamma")
    write(source / "plugins/gamma/scripts/service.yaml", (
        "name: gamma\nextensions:\n  installable:\n    version: 1\n    project: gamma\n    commands: [gamma, shared]\n"
    ))
    write(source / "plugins/gamma/app/pyproject.toml", (
        '[project]\nname = "gamma"\nversion = "1.0"\n[project.scripts]\ngamma = "x:main"\nshared = "x:main"\n'
    ))
    commit(source)
    rows = by_id(plan(harness, platform="linux"))
    alpha = rows[ALPHA_ROW]
    assert alpha["state"] == "malformed" and reason in str(alpha["error"])
    # Every field that validated is kept, so the malformed row still claims ``shared``...
    assert alpha["name"] == "alpha" and alpha["project"] == "alpha" and alpha["commands"] == ["alpha", "shared"]
    if "dependencies" in invalid:
        assert "dependencies" not in alpha  # all-or-nothing: never an understated edge list
    # ...and the healthy peer declaring it cannot become required.
    assert rows[GAMMA]["state"] == "conflict" and "command:shared" in cast("list[str]", rows[GAMMA]["conflicts"])
    assert "command:shared" in cast("list[str]", alpha["conflicts"])


def test_repository_manifest_entries_are_validated_one_by_one(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    tool(source, "tools/svc", "svc")
    tool(source, "tools/dup", "dup")
    write(source / "pyproject.toml", (source / "pyproject.toml").read_text(encoding="utf-8") + (
        'svc = "tools/svc/app"\ndup = "tools/dup/app"\n'
    ))
    write(source / ".copilot-extensions/worktree-manager/installables.yaml", (
        "schema: copilot-extensions.repository-installables\nversion: 1\nregistrations:\n"
        "  - tools/svc/scripts/service.yaml\n  - /abs/service.yaml\n  - 1\n"
        "  - tools/dup/scripts/service.yaml\n  - tools/dup/scripts/service.yaml\n"
    ))
    commit(source)
    result = plan(harness, (source,), platform="linux")
    rows = by_id(result)
    outcome = result["sources"]["repository:owner/adopter"]  # type: ignore[index]
    assert outcome["state"] == "listed"
    assert rows["repository:owner/adopter/svc"]["state"] == "required"
    assert "registrations[1]" in str(rows["repository:owner/adopter:#1"]["error"])
    assert rows["repository:owner/adopter:#2"]["state"] == "malformed"
    # A repeated path is evaluated once and blocked, keeping its claims.
    dup = rows["repository:owner/adopter/dup"]
    assert dup["state"] == "malformed" and "twice" in str(dup["error"]) and dup["commands"] == ["dup"]


def test_an_invalid_yaml_timestamp_in_a_repository_manifest_is_that_source_malformed(adopter: tuple[Path, Path]) -> None:
    harness, source = adopter
    write(source / ".copilot-extensions/worktree-manager/installables.yaml", (
        "schema: copilot-extensions.repository-installables\nversion: 1\ncreated: 2026-99-99\nregistrations: []\n"
    ))
    commit(source)
    result = plan(harness, (source,), platform="linux")
    outcome = result["sources"]["repository:owner/adopter"]  # type: ignore[index]
    assert outcome["state"] == "malformed" and "not valid YAML (ValueError)" in outcome["error"]
    # The healthy plugin selections are still planned.
    assert by_id(result)[BETA]["state"] == "required"


@pytest.mark.parametrize("listings", [1, 2])
def test_a_renamed_registration_listed_twice_retains_the_old_receipt(
    adopter: tuple[Path, Path], tmp_path: Path, listings: int,
) -> None:
    # The installed "old" registration was renamed to "dup". Listed twice, the evaluated row keeps
    # its qualified id but is malformed, so "old" cannot be confirmed absent: retained. Listed
    # once, the owner is fully readable and "old" is authoritatively absent.
    from test_supplementary_install import write as write_json

    from worktree_manager import supplementary_install as si, supplementary_retire as retirement

    harness, source = adopter
    tool(source, "tools/dup", "dup")
    write(source / "pyproject.toml", (source / "pyproject.toml").read_text(encoding="utf-8") + 'dup = "tools/dup/app"\n')
    write(source / ".copilot-extensions/worktree-manager/installables.yaml", (
        "schema: copilot-extensions.repository-installables\nversion: 1\nregistrations:\n"
        + "  - tools/dup/scripts/service.yaml\n" * listings
    ))
    commit(source)
    ctx = si.Context.for_home(tmp_path / "home", "linux")
    write(tmp_path / "home" / ".copilot-extensions" / "install-footprint", "new\n")
    old = {
        "name": "old", "generation": "g1", "commands": ["old"], "dependencies": [],
        "source": {"repository": "owner/adopter", "ref": "main", "commit": "c0", "registration": "tools/dup/scripts/service.yaml"},
    }
    write_json(ctx.receipts_path, {"schema": si.RECEIPTS_SCHEMA, "version": 1, "receipts": {"repository:owner/adopter/old": old}})
    _code, report = retirement.retire(ctx, harness, (source,), dry_run=True)
    (row,) = cast("list[dict[str, object]]", report["installables"])
    assert row["action"] == ("retain" if listings == 2 else "retire"), row
