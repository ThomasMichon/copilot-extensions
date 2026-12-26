"""Git read failures stay with the source that owns the path, and aliases merge by one rule."""
from __future__ import annotations

from collections.abc import Callable, Mapping
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
from typing import cast

import pytest
from test_supplementary_roster import TOOL, _git_calls, adopter, by_id, commit, git, tool, write

from worktree_manager import supplementary_committed as committed
from worktree_manager import supplementary_roster as roster
from worktree_manager.supplementary_roster import MANIFEST, plan

__all__ = ["adopter"]  # the fixture, re-exported for this module's tests

ALPHA = "plugin:alpha@owner/adopter/alpha"
BETA = "plugin:beta@owner/adopter/beta"
RunGit = Callable[..., "subprocess.CompletedProcess[bytes]"]


def bad_source(tmp_path: Path, harness: Path, *, enabled: bool) -> Path:
    """A second, well-formed local marketplace repository selected next to the adopter."""
    bad = tmp_path / "bad"
    git(tmp_path, "init", "-q", str(bad))
    git(bad, "remote", "add", "origin", "https://example.invalid/owner/bad.git")
    write(bad / ".github/plugin/marketplace.json", {"name": "bad-local", "plugins": [{"name": "bad", "source": "./plugins/bad"}]})
    write(bad / "plugins/bad/plugin.json", {"name": "bad"})
    tool(bad, "plugins/bad", "bad")
    write(bad / "pyproject.toml", '[tool.copilot-extensions.python-projects]\nbad = "plugins/bad/app"\n')
    write(bad / MANIFEST, "schema: copilot-extensions.repository-installables\nversion: 1\nregistrations: []\n")
    commit(bad)
    path = harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["bad-local"] = {"source": {"source": "directory", "path": str(bad)}}
    settings["enabledPlugins"]["bad@bad-local"] = enabled
    write(path, settings)
    return bad


def inject(monkeypatch: pytest.MonkeyPatch, fault: Callable[[Path, tuple[str, ...], RunGit], "subprocess.CompletedProcess[bytes] | None"]) -> None:
    """Route every committed Git read through ``fault``; ``None`` falls through to real Git."""
    committed.clear()
    real: RunGit = committed.run_git

    def faulty(root: Path, *args: str, **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        result = fault(Path(root), args, lambda *a: real(root, *a, **kwargs))
        return result if result is not None else real(root, *args, **kwargs)

    monkeypatch.setattr(committed, "run_git", faulty)


def _same(root: Path, other: Path) -> bool:
    return os.path.normcase(root.resolve()) == os.path.normcase(other.resolve())


FAULTS = ("ls-tree-fails", "batch-dies", "batch-garbled", "batch-wrong-type", "batch-truncated")


def _fault(kind: str) -> Callable[[tuple[str, ...], RunGit], "subprocess.CompletedProcess[bytes] | None"]:
    def apply(args: tuple[str, ...], run: RunGit) -> subprocess.CompletedProcess[bytes] | None:
        if kind == "ls-tree-fails" and "ls-tree" in args:
            raise ValueError("git ls-tree failed: fatal: bad tree object")
        if "cat-file" not in args or kind == "ls-tree-fails":
            return None
        if kind == "batch-dies":
            raise subprocess.TimeoutExpired(["git", "cat-file"], 1)
        if kind == "batch-garbled":
            return subprocess.CompletedProcess(list(args), 0, b"\x00not a header\nrubbish", b"")
        output = run(*args).stdout
        if kind == "batch-wrong-type":
            return subprocess.CompletedProcess(list(args), 0, output.replace(b" blob ", b" tree "), b"")
        return subprocess.CompletedProcess(list(args), 0, output[: len(output) // 2], b"")

    return apply


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
@pytest.mark.parametrize("kind", FAULTS)
def test_a_persistent_git_failure_is_scoped_to_its_source(
    adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, enabled: bool,
) -> None:
    harness, _source = adopter
    bad = bad_source(tmp_path, harness, enabled=enabled)
    fault = _fault(kind)
    inject(monkeypatch, lambda root, args, run: fault(args, run) if _same(root, bad) else None)
    result = plan(harness, [bad], platform="linux")
    sources = cast("Mapping[str, Mapping[str, object]]", result["sources"])
    outcome = sources["bad@bad-local"]
    assert outcome["state"] == ("source-unavailable" if enabled else "disabled") and "cannot read" in str(outcome["error"])
    assert sources["repository:owner/bad"]["state"] == "source-unavailable"
    rows = by_id(result)
    assert rows[ALPHA]["state"] == "required" and rows[BETA]["state"] == "required"
    assert not any(row_id.startswith("plugin:bad@") for row_id in rows)
    assert set(cast("list[str]", result["unresolved"])) == {"repository:owner/bad", *(["bad@bad-local"] if enabled else [])}


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
def test_a_catalog_blob_missing_from_the_object_store_is_scoped_to_its_selection(
    adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    harness, _source = adopter
    bad = bad_source(tmp_path, harness, enabled=enabled)
    oid = subprocess.run(
        ["git", "-C", str(bad), "rev-parse", "HEAD:.github/plugin/marketplace.json"], capture_output=True, text=True, check=True,
    ).stdout.strip()
    loose = bad / ".git" / "objects" / oid[:2] / oid[2:]
    loose.chmod(stat.S_IWRITE | stat.S_IREAD)
    loose.unlink()
    committed.clear()
    result = plan(harness, platform="linux")
    outcome = result["sources"]["bad@bad-local"]  # type: ignore[index]
    assert outcome["state"] == ("source-unavailable" if enabled else "disabled") and "missing" in str(outcome["error"])
    assert by_id(result)[ALPHA]["state"] == "required" and by_id(result)[BETA]["state"] == "required"
    assert result["complete"] is (not enabled)


@pytest.mark.parametrize("kind", ["batch-dies", "batch-garbled", "batch-truncated"])
def test_a_batch_reader_that_dies_once_is_restarted(
    adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    harness, _source = adopter
    committed.clear()
    clean = plan(harness, platform="linux")
    fault = _fault(kind)
    failures: list[tuple[str, ...]] = []

    def once(_root: Path, args: tuple[str, ...], run: RunGit) -> subprocess.CompletedProcess[bytes] | None:
        if "cat-file" in args and not failures:
            failures.append(args)
            return fault(args, run)
        return None

    inject(monkeypatch, once)
    calls = _git_calls(monkeypatch)
    assert plan(harness, platform="linux") == clean and failures
    # The restart reads only what the dead batch did not return: a bounded number of processes.
    assert len(calls) <= 20, calls


@pytest.mark.parametrize("scope", ["one-source", "every-source"])
def test_an_unexpected_prefetch_error_never_aborts_planning(
    adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scope: str,
) -> None:
    # Prefetching only batches reads: if a batch raises something unforeseen, the per-path reads
    # that follow produce the same plan.
    harness, _source = adopter
    bad = bad_source(tmp_path, harness, enabled=True)
    committed.clear()
    clean = plan(harness, [bad], platform="linux")
    assert by_id(clean)["plugin:bad@owner/bad/bad"]["state"] == "required"

    def broken(self: committed.CommitReader, paths: object) -> None:
        if scope == "every-source" or _same(self.root, bad):
            raise RuntimeError("unforeseen prefetch failure")

    committed.clear()
    monkeypatch.setattr(committed.CommitReader, "prefetch", broken)
    assert plan(harness, [bad], platform="linux") == clean


def test_merged_state_is_one_rule() -> None:
    merged_state = roster.merged_state
    assert merged_state(["candidate"]) == ("candidate", None)
    assert merged_state(["disabled", "disabled"]) == ("disabled", None)
    assert merged_state(["malformed", "disabled"])[0] == "malformed"
    assert merged_state(["source-unavailable", "candidate"])[0] == "malformed"
    assert merged_state(["candidate", "disabled"]) == ("conflict", "registered by 2 selections (candidate, disabled)")
    assert merged_state(["candidate", "candidate"])[0] == "conflict"


def _alias(source: Path, harness: Path, members: tuple[str, ...], selections: dict[str, bool]) -> None:
    alias = source / "alias"
    for name in members:
        shutil.copytree(source / "plugins" / name, alias / "plugins" / name)
    write(alias / ".github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": n, "source": f"./plugins/{n}"} for n in members],
    })
    commit(source)
    path = harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(alias)}}
    settings["enabledPlugins"] = selections
    write(path, settings)


def test_a_disabled_alias_never_hides_a_malformed_enabled_selection(adopter: tuple[Path, Path]) -> None:
    # The alias copy's project lies outside its plugin, so the enabled selection is malformed; the
    # disabled selection's well-formed row has the same qualified id but must not make it known.
    harness, source = adopter
    _alias(source, harness, ("alpha",), {
        "alpha@adopter-alias": True, "alpha@adopter-local": False, "beta@adopter-local": True, "gamma@adopter-local": True,
    })
    rows = by_id(plan(harness, platform="linux"))
    # One effective identity: the malformed enabled alias makes it malformed, the disabled one is merged in.
    assert "alpha@adopter-alias" not in rows and rows[ALPHA]["state"] == "malformed"
    assert "registered by 2 selections" in str(rows[ALPHA]["error"])
    assert rows[BETA]["state"] == "missing-dependency" and rows[BETA]["unresolved_sources"] == ["alpha@adopter-alias"]


@pytest.mark.parametrize("alias_enabled", [True, False], ids=["both-enabled", "one-disabled"])
def test_an_identity_selected_through_two_aliases_conflicts_in_the_roster(adopter: tuple[Path, Path], alias_enabled: bool) -> None:
    harness, source = adopter
    # A marketplace rooted at plugins/ names the very same plugin directories: one identity, two selections.
    write(source / "plugins/.github/plugin/marketplace.json", {
        "name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./alpha"}],
    })
    commit(source)
    path = harness / ".github/copilot/settings.json"
    settings = json.loads(path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(source / "plugins")}}
    settings["enabledPlugins"] = {"alpha@adopter-alias": alias_enabled, "alpha@adopter-local": True, "beta@adopter-local": True}
    write(path, settings)
    rows = cast("list[Mapping[str, object]]", plan(harness, platform="linux")["installables"])
    alpha = [row for row in rows if row["id"] == ALPHA]
    # Consumers see one effective identity per id, never the raw alias rows.
    assert [row["state"] for row in alpha] == ["conflict"]
    assert "registered by 2 selections" in str(alpha[0]["error"])
    beta = by_id({"installables": rows})[BETA]
    assert beta["state"] == "missing-dependency" and "unresolved_sources" not in beta


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
def test_a_failed_plan_recovers_at_the_same_commit_without_clearing_the_cache(
    adopter: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    harness, _source = adopter
    bad = bad_source(tmp_path, harness, enabled=True)
    broken = [True]
    fault = _fault("ls-tree-fails")
    inject(monkeypatch, lambda root, args, run: fault(args, run) if broken[0] and _same(root, bad) else None)
    first = plan(harness, [bad], platform="linux")
    assert cast("Mapping[str, Mapping[str, object]]", first["sources"])["bad@bad-local"]["state"] == "source-unavailable"
    broken[0] = False  # the transient Git failure is over; the reader cache is not cleared
    second = plan(harness, [bad], platform="linux")
    assert second["complete"] is True and by_id(second)["plugin:bad@owner/bad/bad"]["state"] == "required"
    assert cast("Mapping[str, Mapping[str, object]]", second["sources"])["repository:owner/bad"]["state"] != "source-unavailable"

    # A blob missing from the object store is read again once it is restored.
    oid = subprocess.run(
        ["git", "-C", str(bad), "rev-parse", "HEAD:plugins/bad/scripts/service.yaml"], capture_output=True, text=True, check=True,
    ).stdout.strip()
    loose = bad / ".git" / "objects" / oid[:2] / oid[2:]
    loose.chmod(stat.S_IWRITE | stat.S_IREAD)
    content = loose.read_bytes()
    committed.clear()
    loose.unlink()
    settings_path = harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["enabledPlugins"]["bad@bad-local"] = enabled
    write(settings_path, settings)
    third = plan(harness, platform="linux")
    assert cast("Mapping[str, Mapping[str, object]]", third["sources"])["bad@bad-local"]["state"] == (
        "source-unavailable" if enabled else "disabled"
    )
    loose.write_bytes(content)
    fourth = plan(harness, platform="linux")
    assert by_id(fourth)["plugin:bad@owner/bad/bad"]["state"] == ("required" if enabled else "disabled")


def test_listing_chunks_are_budgeted_in_utf16_units(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    listings: list[list[str]] = []

    def record(_root: Path, *args: str, **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        if "ls-tree" in args:
            listings.append(list(args[args.index("--") + 1:]))
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    monkeypatch.setattr(committed, "run_git", record)
    paths = [f"p{index}/" + "\U0001F600" * 24 for index in range(600)]
    committed.CommitReader(tmp_path, "0" * 40).prefetch(paths)
    assert sorted(path for chunk in listings for path in chunk) == sorted(paths) and len(listings) > 1
    for chunk in listings:
        # About 19k Python characters but 32k UTF-16 code units: Windows counts each emoji as two.
        assert len(subprocess.list2cmdline(chunk).encode("utf-16-le")) // 2 <= committed._COMMAND_BUDGET


def _claims_shared(root: Path, name: str) -> None:
    write(root / "scripts/service.yaml", TOOL.format(name=name, project=name, commands=f"{name}, shared", dependencies=""))
    write(root / "app/pyproject.toml", f'[project]\nname = "{name}"\nversion = "1.0"\n[project.scripts]\n{name} = "x:main"\nshared = "x:main"\n')


@pytest.mark.parametrize("alpha_selection", ["two-enabled-aliases", "enabled-and-disabled-aliases", "disabled", "malformed-alias"])
def test_a_shared_command_blocks_every_claimant_whatever_its_state(adopter: tuple[Path, Path], alpha_selection: str) -> None:
    harness, source = adopter
    _claims_shared(source / "plugins/alpha", "alpha")
    tool(source, "plugins/gamma", "gamma")
    _claims_shared(source / "plugins/gamma", "gamma")
    if alpha_selection == "malformed-alias":
        shutil.copytree(source / "plugins/alpha", source / "alias/plugins/alpha")
        market, path = {"name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./plugins/alpha"}]}, source / "alias"
    else:
        market, path = {"name": "adopter-alias", "plugins": [{"name": "alpha", "source": "./alpha"}]}, source / "plugins"
    write(path / ".github/plugin/marketplace.json", market)
    commit(source)
    settings_path = harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["extraKnownMarketplaces"]["adopter-alias"] = {"source": {"source": "directory", "path": str(path)}}
    settings["enabledPlugins"] = {
        "two-enabled-aliases": {"alpha@adopter-alias": True, "alpha@adopter-local": True},
        "enabled-and-disabled-aliases": {"alpha@adopter-alias": True, "alpha@adopter-local": False},
        "disabled": {"alpha@adopter-local": False},
        "malformed-alias": {"alpha@adopter-alias": True, "alpha@adopter-local": False},
    }[alpha_selection] | {"gamma@adopter-local": True}
    write(settings_path, settings)
    rows = by_id(plan(harness, platform="linux"))
    gamma = rows["plugin:gamma@owner/adopter/gamma"]
    assert gamma["state"] == "conflict" and "command:shared" in cast("list[str]", gamma["conflicts"])
    alpha = [row for key, row in rows.items() if key.startswith("plugin:alpha@") or key.startswith("alpha@")]
    assert alpha and all(row["state"] != "required" for row in alpha)
    assert any("command:shared" in cast("list[str]", row.get("conflicts", [])) for row in alpha)


def _unreadable_path(monkeypatch: pytest.MonkeyPatch, broken: str) -> None:
    """Fail the committed read of one path as an object-store failure would."""
    real = roster._show

    def show(binding: object, relative: str) -> bytes | None:
        if relative == broken:
            raise committed.ReadFailed(f"cannot read {relative}: object missing")
        return real(binding, relative)  # type: ignore[arg-type]

    monkeypatch.setattr(roster, "_show", show)


@pytest.mark.parametrize("enabled", [True, False], ids=["enabled", "disabled"])
def test_an_unreadable_project_keeps_the_registrations_parsed_claims(
    adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, enabled: bool,
) -> None:
    harness, source = adopter
    _claims_shared(source / "plugins/alpha", "alpha")
    tool(source, "plugins/gamma", "gamma")
    _claims_shared(source / "plugins/gamma", "gamma")
    commit(source)
    settings_path = harness / ".github/copilot/settings.json"
    settings = json.loads(settings_path.read_text(encoding="utf-8"))
    settings["enabledPlugins"]["alpha@adopter-local"] = enabled
    write(settings_path, settings)
    committed.clear()
    _unreadable_path(monkeypatch, "plugins/alpha/app/pyproject.toml")
    result = plan(harness, platform="linux")
    sources = cast("Mapping[str, Mapping[str, object]]", result["sources"])
    assert sources["alpha@adopter-local"]["state"] == ("source-unavailable" if enabled else "disabled")
    rows = by_id(result)
    alpha = rows["alpha@adopter-local"]
    assert alpha["state"] != "required" and "command:shared" in cast("list[str]", alpha["conflicts"])
    assert alpha["commands"] == ["alpha", "shared"]
    gamma = rows["plugin:gamma@owner/adopter/gamma"]
    assert gamma["state"] == "conflict" and "command:shared" in cast("list[str]", gamma["conflicts"])


def _repository(source: Path, projects: str, entries: int, shared: int | None) -> list[str]:
    """``entries`` repository registrations; the ``shared``-th one also claims ``shared``."""
    relatives = []
    for index in range(entries):
        name = f"svc{index}"
        tool(source, f"tools/{name}", name)
        if index == shared:
            _claims_shared(source / f"tools/{name}", name)
        projects += f'{name} = "tools/{name}/app"\n'
        relatives.append(f"tools/{name}/scripts/service.yaml")
    write(source / "pyproject.toml", projects)
    write(source / MANIFEST, (
        "schema: copilot-extensions.repository-installables\nversion: 1\nregistrations:\n"
        + "".join(f"  - {relative}\n" for relative in relatives)
    ))
    return relatives


@pytest.mark.parametrize("entries", [2, 3])
@pytest.mark.parametrize("unread", ["registration", "project"])
def test_an_unreadable_repository_entry_never_hides_its_siblings_claims(
    adopter: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, entries: int, unread: str,
) -> None:
    """Property: whichever of N entries fails to read, every other entry is read and keeps its claims."""
    harness, source = adopter
    tool(source, "plugins/gamma", "gamma")
    _claims_shared(source / "plugins/gamma", "gamma")
    shared_choices: list[int | None] = [None, *range(entries)]
    projects = (source / "pyproject.toml").read_text(encoding="utf-8")
    relatives = _repository(source, projects, entries, None)
    for shared in shared_choices:
        _repository(source, projects, entries, shared)
        commit(source)
        for failing in range(entries):
            monkeypatch.undo()
            committed.clear()
            broken = relatives[failing] if unread == "registration" else f"tools/svc{failing}/app/pyproject.toml"
            _unreadable_path(monkeypatch, broken)
            case = f"shared={shared} failing={failing}"
            result = plan(harness, (source,), platform="linux")
            sources = cast("Mapping[str, Mapping[str, object]]", result["sources"])
            assert sources["repository:owner/adopter"]["state"] == "source-unavailable", case
            assert "repository:owner/adopter" in cast("list[str]", result["unresolved"]), case
            rows = by_id(result)
            for index in range(entries):
                if index == failing:
                    row = rows[f"repository:owner/adopter:{relatives[index]}"]
                    assert row["state"] == "malformed", case
                    # A parsed-but-unreadable entry still claims what it parsed.
                    assert (unread == "project") is bool(row.get("commands")), case
                    continue
                row = rows[f"repository:owner/adopter/svc{index}"]
                expected = [f"svc{index}", "shared"] if index == shared else [f"svc{index}"]
                assert row["commands"] == expected, case
                assert row["state"] == ("conflict" if index == shared else "required"), case
            gamma = rows["plugin:gamma@owner/adopter/gamma"]
            claimed = shared is not None and (shared != failing or unread == "project")
            assert gamma["state"] == ("conflict" if claimed else "required"), case
            assert ALPHA in rows and rows[ALPHA]["state"] == "required", case
