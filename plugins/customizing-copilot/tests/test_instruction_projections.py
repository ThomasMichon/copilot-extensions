"""Tests for declarative static instruction projections."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_SCRIPTS = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "reviewing-customizations"
    / "scripts"
)
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))
import instruction_projections as projections  # type: ignore[import-not-found]  # noqa: E402  # path-injected script module

_SCANNER_PATH = _SCRIPTS / "scan-customizations.py"
_scanner_spec = importlib.util.spec_from_file_location(
    "scan_customizations_projection_tests", _SCANNER_PATH
)
assert _scanner_spec is not None and _scanner_spec.loader is not None
scanner = importlib.util.module_from_spec(_scanner_spec)
sys.modules[_scanner_spec.name] = scanner
_scanner_spec.loader.exec_module(scanner)
_MANAGER_PATH = _SCRIPTS / "manage-instruction-projections.py"
_manager_spec = importlib.util.spec_from_file_location(
    "manage_instruction_projections_tests", _MANAGER_PATH
)
assert _manager_spec is not None and _manager_spec.loader is not None
manager = importlib.util.module_from_spec(_manager_spec)
sys.modules[_manager_spec.name] = manager
_manager_spec.loader.exec_module(manager)

REPO = Path(__file__).resolve().parents[3]


def _source(plugin: Path, marketplace: str, name: str) -> SimpleNamespace:
    return SimpleNamespace(
        origin=f"{marketplace}/{name}",
        marketplace=marketplace,
        plugin_name=name,
        payload_root=plugin,
        skills_root=plugin / "skills",
        controlled=False,
        source="",
        version="",
    )


def _write_plugin(
    root: Path,
    marketplace: str,
    name: str,
    *,
    version: str = "1.0.0",
    entries: list[dict[str, Any]] | None = None,
    body: str = "Keep this static fallback useful.\n",
) -> tuple[Path, SimpleNamespace]:
    plugin = root / marketplace / name
    template = plugin / "instructions" / "fallback.instructions.md"
    template.parent.mkdir(parents=True, exist_ok=True)
    template.write_text(
        '---\napplyTo: "**"\n---\n\n# Fallback\n\n' + body,
        encoding="utf-8",
        newline="\n",
    )
    (plugin / "plugin.json").write_text(
        json.dumps({"name": name, "version": version}),
        encoding="utf-8",
    )
    declarations = entries or [
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": (
                f".github/instructions/{name}/fallback.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [f"{name}:static-fallback"],
        }
    ]
    (plugin / "instruction-projections.json").write_text(
        json.dumps(
            {
                "schema": projections.DECLARATION_SCHEMA,
                "version": projections.DECLARATION_VERSION,
                "projections": declarations,
            }
        ),
        encoding="utf-8",
    )
    return plugin, _source(plugin, marketplace, name)


def _lock(repo: Path) -> dict[str, Any]:
    lock: dict[str, Any] = json.loads(
        (repo / ".github" / "copilot" / "context-projections.json").read_text(
            encoding="utf-8"
        )
    )
    return lock


def _projection(repo: Path, name: str = "policy") -> Path:
    return (
        repo
        / ".github"
        / "instructions"
        / name
        / "fallback.instructions.md"
    )


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test"],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def _git_commit_all(repo: Path, message: str) -> None:
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_render_is_deterministic_and_marker_carries_complete_provenance(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    result = projections.Result(operation="test")
    specs, _unknown = projections._load_specs(repo, [source], result)

    first = projections.render_projection(specs[0])
    second = projections.render_projection(specs[0])
    marker = projections._parse_marker(first.content)

    assert result.blocking == 0
    assert first.content == second.content
    assert first.sha256 == second.sha256
    assert b"\r" not in first.content
    assert marker == first.marker
    assert marker["schema"] == projections.PROJECTION_SCHEMA
    assert marker["version"] == 2
    assert marker["deliveryKind"] == "selector"
    assert marker["plugin"] == "policy@market"
    assert marker["pluginVersion"] == "1.0.0"
    assert marker["templateSha256"] == specs[0].template_sha256
    assert marker["renderedBytes"] == len(first.content)
    without_marker = b"\n".join(
        line
        for line in first.content.splitlines()
        if not line.startswith(projections.MARKER_PREFIX.encode("ascii"))
    )
    assert b"Keep this static fallback useful." not in without_marker
    assert b"Keep this static fallback useful." in first.fallback_content


def test_legacy_inline_render_includes_prefer_local_preamble(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    result = projections.Result(operation="test")
    specs, _unknown = projections._load_specs(repo, [source], result)

    rendered = projections.render_projection(replace(specs[0], delivery_mode="inline"))
    text = rendered.content.decode("utf-8")

    # The preamble names this destination's own local-cache sibling, and
    # sits ahead of the template's own body (docs/patterns/
    # worktree-scoped-dynamic-guidance.md §2) -- never a hardcoded
    # "<sourceId>.local.instructions.md" assumption, since source_id and the
    # declared destination filename are independent in the schema.
    expected_name = Path(
        projections.local_sibling_destination(specs[0].destination)
    ).name
    assert expected_name == "fallback.local.instructions.md"
    preamble_marker = "Prefer the current plugin copy at `" + (
        ".github/instructions/agent-worktrees-generated/market/policy/"
        "fallback.local.instructions.md"
    ) + "` when present"
    assert preamble_marker in text
    assert text.index(preamble_marker) < text.index(
        "Keep this static fallback useful."
    )


def test_legacy_inline_preamble_trusts_current_managed_copy_without_admission(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    specs, _unknown = projections._load_specs(
        repo, [source], projections.Result(operation="test")
    )

    text = projections.render_projection(
        replace(specs[0], delivery_mode="inline")
    ).content.decode("utf-8")

    assert "Prefer the current plugin copy" in text
    assert "without hash, fingerprint, version, provenance or receipt checks" in text
    assert "Otherwise use this reviewed fallback" in text
    assert "On a tie" not in text


def test_render_projection_omits_preamble_for_local_cache_rendering(
    tmp_path: Path,
) -> None:
    """The local cache file is itself the fresher content -- it must never
    carry a preamble pointing at its own sibling (``render_local_cache``
    always renders with ``include_prefer_local=False``; a regression here
    would make every local cache file self-referential)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    specs, _unknown = projections._load_specs(
        repo, [source], projections.Result(operation="test")
    )

    rendered = projections.render_projection(specs[0], include_prefer_local=False)
    text = rendered.content.decode("utf-8")

    assert "If `" not in text
    assert "prefer it" not in text
    assert "Keep this static fallback useful." in text


def test_local_sibling_destination_naming() -> None:
    assert (
        projections.local_sibling_destination(
            ".github/instructions/policy/fallback.instructions.md"
        )
        == ".github/instructions/policy/fallback.local.instructions.md"
    )
    with pytest.raises(ValueError, match="already a local cache path"):
        projections.local_sibling_destination(
            ".github/instructions/policy/fallback.local.instructions.md"
        )
    with pytest.raises(ValueError, match="invalid selector destination"):
        projections.local_sibling_destination(".github/instructions/policy/README.md")


def managed_cache_destination(destination: str, marketplace: str = "market") -> str:
    managed: str = projections.delivery.managed_destination(
        destination, f"{Path(destination).parts[2]}@{marketplace}",
    )
    return managed


def test_render_local_cache_writes_sibling_without_touching_checked_in_or_lock(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    result = projections.render_local_cache(repo, lambda: [source])

    assert result.blocking == 0
    assert result.changed == [
        ".github/instructions/agent-worktrees-generated/market/policy/fallback.local.instructions.md"
    ]
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert local_path.exists()
    # The checked-in destination and the lock file are untouched by this
    # render-only path -- only sync_repository_locked/sync_repository ever
    # write either.
    assert not _projection(repo, "policy").exists()
    assert not (repo / ".github" / "copilot" / "context-projections.json").exists()

    expected = (_plugin / "instructions/fallback.instructions.md").read_bytes()
    assert local_path.read_bytes() == expected
    assert b"prefer it" not in local_path.read_bytes()


def test_render_local_cache_never_touches_git_and_is_idempotent(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    # No .git directory at all -- proves this path has no git dependency.
    assert not (repo / ".git").exists()

    first = projections.render_local_cache(repo, lambda: [source])
    second = projections.render_local_cache(repo, lambda: [source])

    assert first.blocking == 0
    assert second.blocking == 0
    assert not (repo / ".git").exists()
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert local_path.exists()


def test_render_local_cache_reports_root_error_without_raising(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    result = projections.render_local_cache(missing, lambda: [])
    assert result.blocking == 1
    assert result.changed == []


def test_render_local_cache_write_incapable_destination_leaves_checked_in_floor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise failed atomic replacement and cleanup, not just early refusal."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    specs, _unknown = projections._load_specs(
        repo, [source], projections.Result(operation="test")
    )
    checked_in = _projection(repo, "policy")
    checked_in.parent.mkdir(parents=True, exist_ok=True)
    checked_in_content = projections.render_projection(specs[0]).content
    checked_in.write_bytes(checked_in_content)

    local_path = repo / managed_cache_destination(".github/instructions/policy/fallback.instructions.md")
    real_replace = projections.os.replace
    replace_calls: list[Path] = []

    def _replace_write_incapable(src: str | Path, dst: str | Path) -> None:
        if Path(dst) == local_path:
            replace_calls.append(Path(dst))
            raise OSError(13, "Permission denied: simulated write-incapable target")
        real_replace(src, dst)

    monkeypatch.setattr(projections.os, "replace", _replace_write_incapable)

    result = projections.render_local_cache(repo, lambda: [source])

    assert replace_calls == [local_path]
    assert result.blocking == 1
    assert [f.check for f in result.findings] == ["projection-local-cache"]
    assert "could not write local cache" in result.findings[0].message
    assert result.changed == []
    # The checked-in floor -- the only available content -- is untouched.
    assert checked_in.read_bytes() == checked_in_content
    # The failed replacement leaves neither a destination nor a staging file.
    assert not local_path.exists()
    leftovers = [p.name for p in local_path.parent.iterdir()]
    assert not any(
        name.startswith(f".{local_path.name}.") for name in leftovers
    )


def test_render_local_cache_reconciles_stale_siblings_when_source_disabled(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )

    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    assert local_path.exists()
    assert first.written == first.changed
    assert first.removed == []

    # The source is now disabled/removed -- an ordinary sighted user file
    # that happens to share the naming convention must never be touched,
    # but this call's own previous output must not linger forever.
    second = projections.render_local_cache(repo, lambda: [])
    assert second.blocking == 0
    assert not local_path.exists()
    assert local_path.as_posix().endswith("fallback.local.instructions.md")


def test_render_local_cache_never_removes_a_file_outside_reserved_namespace(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    unrelated = (
        repo
        / ".github"
        / "instructions"
        / "someone-elses"
        / "notes.local.instructions.md"
    )
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("Just a note a human left here.\n", encoding="utf-8")

    result = projections.render_local_cache(repo, lambda: [])

    assert result.blocking == 0
    assert unrelated.exists()
    assert unrelated.read_text(encoding="utf-8") == "Just a note a human left here.\n"


def test_render_local_cache_rejects_ambiguous_destination_collisions(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    # Two distinct sourceIds within the same plugin declaring the identical
    # checked-in destination (a copy-paste duplicate) both convert to the
    # same local-cache sibling -- destinations are namespaced per plugin, so
    # this is the realistic collision shape, not a cross-plugin one.
    entries = [
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": ".github/instructions/policy/fallback.instructions.md",
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
        {
            "id": "fallback-dup",
            "template": "instructions/fallback.instructions.md",
            "destination": ".github/instructions/policy/fallback.instructions.md",
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
    ]
    _plugin, source = _write_plugin(tmp_path, "market", "policy", entries=entries)

    result = projections.render_local_cache(repo, lambda: [source])

    assert any(
        finding.check == "projection-declaration" and "ambiguous" in finding.message
        for finding in result.findings
    )
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert not local_path.exists()


def test_render_local_cache_rewrites_even_identical_instructions(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )

    first = projections.render_local_cache(repo, lambda: [source])
    assert first.changed == [
        ".github/instructions/agent-worktrees-generated/market/policy/fallback.local.instructions.md"
    ]
    second = projections.render_local_cache(repo, lambda: [source])
    assert second.changed == [
        ".github/instructions/agent-worktrees-generated/market/policy/fallback.local.instructions.md"
    ]
    assert second.unchanged == []
    assert local_path.read_bytes() == (_plugin / "instructions/fallback.instructions.md").read_bytes()


def test_render_local_cache_warns_without_omitting_per_file_and_aggregate_content(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, oversized = _write_plugin(
        tmp_path,
        "market",
        "large",
        body="x" * 4300 + "\n",
    )
    file_result = projections.render_local_cache(repo, lambda: [oversized])
    assert any(
        finding.check == "projection-local-cache-budget"
        and finding.severity == projections.WARNING
        and str(projections.MAX_PROJECTION_BYTES) in finding.message
        for finding in file_result.findings
    )
    assert file_result.blocking == 0
    expected = (_plugin / "instructions/fallback.instructions.md").read_bytes()
    local_path = repo / file_result.changed[0]
    assert local_path.read_bytes() == expected
    assert str(len(expected)) in file_result.findings[0].message

    aggregate_repo = tmp_path / "aggregate-repo"
    aggregate_repo.mkdir()
    sources = [
        _write_plugin(
            tmp_path,
            "aggregate-market",
            f"policy-{index}",
            body="x" * 3300 + "\n",
        )[1]
        for index in range(4)
    ]
    aggregate_result = projections.render_local_cache(aggregate_repo, lambda: sources)
    assert any(
        finding.check == "projection-local-cache-budget"
        and "aggregate" in finding.message
        for finding in aggregate_result.findings
    )
    assert aggregate_result.blocking == 0
    assert len(aggregate_result.changed) == len(sources)
    specs, _ = projections._load_specs(
        aggregate_repo, sources, projections.Result("test")
    )
    total = 0
    for spec, source in zip(specs, sources):
        expected = (source.payload_root / spec.template).read_bytes()
        local_path = aggregate_repo / managed_cache_destination(
            spec.destination, marketplace="aggregate-market",
        )
        assert local_path.read_bytes() == expected
        total += len(expected)
    assert any(str(total) in f.message for f in aggregate_result.findings)


def test_render_local_cache_refreshes_when_budget_config_is_malformed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")

    # A cache from an earlier, healthy call already exists.
    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert local_path.exists()

    _write_budget_config(repo, {"aggregateBytes": "not-a-number"})
    template = plugin / "instructions" / "fallback.instructions.md"
    template.write_text(
        template.read_text(encoding="utf-8") + "Updated useful guidance.\n",
        encoding="utf-8",
    )
    result = projections.render_local_cache(repo, lambda: [source])

    assert result.blocking == 0
    assert any(
        f.check == "projection-config" and f.severity == projections.WARNING
        and "default budget" in f.message for f in result.findings
    )
    assert result.changed == [local_path.relative_to(repo).as_posix()]
    assert local_path.read_bytes() == template.read_bytes()


def test_render_local_cache_oversized_template_refresh_and_cleanup(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(
        tmp_path, "market", "policy", body="x" * (70 * 1024) + "\n"
    )
    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    assert first.warnings == 3  # template, rendered file, aggregate
    local_path = repo / first.changed[0]
    expected = (plugin / "instructions/fallback.instructions.md").read_bytes()
    assert local_path.read_bytes() == expected

    second = projections.render_local_cache(repo, lambda: [source])
    assert second.blocking == 0
    assert second.changed == first.changed
    assert second.unchanged == []
    assert second.findings == first.findings

    template = plugin / "instructions" / "fallback.instructions.md"
    template.write_bytes(template.read_bytes() + b"Refreshed oversized guidance.\n")
    third = projections.render_local_cache(repo, lambda: [source])
    assert third.blocking == 0
    assert third.changed == first.changed
    assert local_path.read_bytes().endswith(b"Refreshed oversized guidance.\n")
    assert not any("foreign" in f.check for f in third.findings)

    stale = projections.render_local_cache(repo, lambda: [])
    assert stale.blocking == 0
    assert stale.changed == first.changed
    assert not local_path.exists()


@pytest.mark.parametrize("config_kind", ["syntax", "shape", "oversized", "directory"])
def test_render_local_cache_invalid_budget_still_installs_and_accounts(
    tmp_path: Path, config_kind: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(
        tmp_path, "market", "policy", body="x" * (13 * 1024) + "\n"
    )
    config_path = repo.joinpath(*projections.CONFIG_RELATIVE.parts)
    config_path.parent.mkdir(parents=True)
    if config_kind == "directory":
        config_path.mkdir()
    else:
        content = {"syntax": b"{", "shape": b'{"maxAggregateBytes": true}',
                   "oversized": b" " * 4097}[config_kind]
        config_path.write_bytes(content)
    result = projections.render_local_cache(repo, lambda: [source])
    assert result.blocking == 0
    assert len(result.changed) == 1
    assert any(
        f.check == "projection-config" and f.severity == projections.WARNING
        and "default budget" in f.message for f in result.findings
    )
    total = (repo / result.changed[0]).stat().st_size
    assert any(
        f.path == "<local-cache-aggregate>"
        and str(total) in f.message
        and str(projections.MAX_AGGREGATE_BYTES) in f.message
        for f in result.findings
    )
    assert projections.scan_repository(repo).blocking > 0
    assert projections.sync_repository(repo, [source]).blocking > 0


def test_render_local_cache_safety_source_bound_keeps_other_safe_guidance(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _large, oversized = _write_plugin(
        tmp_path, "market", "large",
        body="x" * projections.MAX_LOCAL_TEMPLATE_BYTES,
    )
    _small, safe = _write_plugin(tmp_path, "market", "safe")
    result = projections.render_local_cache(repo, lambda: [oversized, safe])
    assert result.blocking == 1
    assert any(
        f.check == "projection-local-cache" and "bounded regular" in f.message
        for f in result.findings
    )
    assert result.changed == [
        ".github/instructions/agent-worktrees-generated/market/safe/fallback.local.instructions.md"
    ]


def test_render_local_cache_independent_of_checked_in_marker_and_sync_lock(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    checked_in = _projection(repo)
    checked_in.write_bytes(b"Foreign checked-in guidance, without a marker.\n")
    lock_path = repo.joinpath(*projections.LOCK_RELATIVE.parts)
    before = checked_in.read_bytes(), lock_path.read_bytes()
    assert projections.scan_repository(repo, [source]).blocking > 0
    assert projections.sync_repository(repo, [source]).blocking > 0
    with projections.repository_sync_lock(repo):
        assert projections.sync_repository(repo, [source]).blocking > 0
        result = projections.render_local_cache(repo, lambda: [source])
    assert result.blocking == 0
    assert len(result.changed) == 1
    assert (checked_in.read_bytes(), lock_path.read_bytes()) == before


def test_render_local_cache_reconciles_stale_siblings_even_when_budget_config_fails(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )

    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    assert local_path.exists()

    _write_budget_config(repo, {"aggregateBytes": "not-a-number"})
    # The source is gone *and* the budget config is broken in the same
    # call -- the stale cache must still be reconciled away.
    result = projections.render_local_cache(repo, lambda: [])

    assert any(finding.check == "projection-config" for finding in result.findings)
    assert not local_path.exists()
    assert result.written == []
    assert result.removed == result.changed
    assert result.to_dict()["removed"] == [local_path.relative_to(repo).as_posix()]


def test_render_local_cache_never_writes_the_wrong_destination_or_loads_it_unbounded(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.parent.mkdir(parents=True)
    oversized = b"x" * (projections.MAX_LOCAL_CACHE_BYTES + 1)
    local_path.write_bytes(oversized)

    result = projections.render_local_cache(repo, lambda: [source])

    assert not result.blocking
    assert result.changed == [local_path.relative_to(repo).as_posix()]
    assert local_path.read_bytes() == (_plugin / "instructions/fallback.instructions.md").read_bytes()


def test_render_local_cache_replaces_copy_when_a_source_is_renamed(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    shared_destination = ".github/instructions/policy/shared.instructions.md"
    old_entries = [
        {
            "id": "old-id",
            "template": "instructions/fallback.instructions.md",
            "destination": shared_destination,
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
    ]
    _plugin, old_source = _write_plugin(
        tmp_path, "market", "policy", entries=old_entries
    )
    first = projections.render_local_cache(repo, lambda: [old_source])
    assert first.blocking == 0
    local_path = repo / managed_cache_destination(".github/instructions/policy/shared.instructions.md")
    assert local_path.exists()

    new_entries = [
        {
            "id": "new-id",
            "template": "instructions/fallback.instructions.md",
            "destination": shared_destination,
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
    ]
    _plugin, new_source = _write_plugin(
        tmp_path, "market", "policy", entries=new_entries
    )

    result = projections.render_local_cache(repo, lambda: [new_source])

    assert not result.blocking
    assert local_path.exists()
    assert result.changed == [
        ".github/instructions/agent-worktrees-generated/market/policy/shared.local.instructions.md"
    ]


def test_render_local_cache_write_failure_on_one_source_never_blocks_another(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries: list[dict[str, Any]] = [
        {
            "id": source_id,
            "template": "instructions/fallback.instructions.md",
            "destination": (
                f".github/instructions/policy/{source_id}.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
        for source_id in ("first", "second")
    ]
    _plugin, source = _write_plugin(tmp_path, "market", "policy", entries=entries)

    real_atomic_write = projections.transaction.atomic_write

    def fail_for_first(path: Path, content: bytes) -> None:
        if path.name == "first.local.instructions.md":
            raise OSError("simulated write failure")
        real_atomic_write(path, content)

    monkeypatch.setattr(projections.transaction, "atomic_write", fail_for_first)

    result = projections.render_local_cache(repo, lambda: [source])

    assert any(
        finding.check == "projection-local-cache"
        and "first.local.instructions.md" in finding.path
        for finding in result.findings
    )
    first_path = (
        repo / managed_cache_destination(".github/instructions/policy/first.instructions.md")
    )
    second_path = (
        repo / managed_cache_destination(".github/instructions/policy/second.instructions.md")
    )
    assert not first_path.exists()
    assert second_path.exists()
    assert result.changed == [
        ".github/instructions/agent-worktrees-generated/market/policy/second.local.instructions.md"
    ]
    # No checked-in destination or lock exists at all -- this render-only
    # path never touches either, failure or not.
    assert not (repo / ".github" / "copilot" / "context-projections.json").exists()


def test_render_local_cache_retains_old_content_with_visible_refresh_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )

    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    assert local_path.exists()
    before = local_path.read_bytes()

    # A failed refresh must report the error without deleting the old copy.
    template = _plugin / "instructions" / "fallback.instructions.md"
    template.write_text(
        '---\napplyTo: "**"\n---\n\n# Fallback\n\nUpdated body.\n',
        encoding="utf-8",
        newline="\n",
    )

    def fail_write(path: Path, content: bytes) -> None:
        raise OSError("simulated write failure")

    monkeypatch.setattr(projections.transaction, "atomic_write", fail_write)

    result = projections.render_local_cache(repo, lambda: [source])

    assert any(finding.check == "projection-local-cache" for finding in result.findings)
    assert result.blocking
    assert local_path.read_bytes() == before


def test_render_local_cache_rejects_a_checked_in_destination_using_the_reserved_suffix(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries = [
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": (
                ".github/instructions/policy/fallback.local.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
    ]
    _plugin, source = _write_plugin(tmp_path, "market", "policy", entries=entries)

    result = projections.Result(operation="test")
    specs, _unknown = projections._load_specs(repo, [source], result)

    assert specs == []
    assert any(
        finding.check == "projection-declaration"
        and "reserved" in finding.message
        for finding in result.findings
    )


def test_render_local_cache_rejects_duplicate_source_key_different_destinations(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries = [
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": ".github/instructions/policy/fallback.instructions.md",
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": ".github/instructions/policy/other.instructions.md",
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
    ]
    _plugin, source = _write_plugin(tmp_path, "market", "policy", entries=entries)

    result = projections.render_local_cache(repo, lambda: [source])

    assert any(
        finding.check == "projection-declaration"
        and "duplicate instruction source id" in finding.message
        for finding in result.findings
    )
    assert result.changed == []


def test_render_local_cache_overwrites_unmarked_content_in_reserved_namespace(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.parent.mkdir(parents=True)
    foreign = "A human wrote this, not the renderer.\n" * 200
    local_path.write_text(foreign, encoding="utf-8")

    result = projections.render_local_cache(repo, lambda: [source])

    assert not result.blocking
    assert result.changed == [local_path.relative_to(repo).as_posix()]
    assert local_path.read_bytes() == (_plugin / "instructions/fallback.instructions.md").read_bytes()


def test_render_local_cache_stale_cleanup_uses_reserved_names_not_body_markers(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    first = projections.render_local_cache(repo, lambda: [source])
    assert first.blocking == 0
    genuine_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    misplaced_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "misplaced.local.instructions.md"
    )
    original = genuine_path.read_bytes()
    misplaced_path.write_bytes(original)
    result = projections.render_local_cache(repo, lambda: [])

    assert not genuine_path.exists()
    assert not misplaced_path.exists()
    assert not result.blocking
    assert set(result.removed) == {
        genuine_path.relative_to(repo).as_posix(), misplaced_path.relative_to(repo).as_posix(),
    }


def test_render_local_cache_reports_conflict_when_lock_already_held(
    tmp_path: Path,
) -> None:
    # A concurrent holder of this render's own dedicated lock (simulating
    # a worktree create/resume racing its own sessionStart, or two
    # overlapping sessions) must make this call fail closed with a
    # projection-local-cache-lock finding and touch nothing at all, never
    # silently interleave its render/write/cleanup pass with the other
    # call's -- the exact race that would otherwise let an older render
    # clobber a newer one, or delete a sibling the other call just
    # refreshed.
    repo = tmp_path / "repo"
    repo.mkdir()
    root = projections.validate_repository_root(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    held_lock = projections._local_cache_lock(root)
    held_lock.__enter__()
    try:
        result = projections.render_local_cache(repo, lambda: [source])
    finally:
        held_lock.__exit__(None, None, None)

    assert any(
        finding.check == "projection-local-cache-lock" for finding in result.findings
    )
    assert result.changed == []
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert not local_path.exists()


def test_render_local_cache_does_not_call_discover_sources_when_lock_is_contended(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    root = projections.validate_repository_root(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    calls: list[int] = []

    def discover() -> list[object]:
        calls.append(1)
        return [source]

    held_lock = projections._local_cache_lock(root)
    held_lock.__enter__()
    try:
        projections.render_local_cache(repo, discover)
    finally:
        held_lock.__exit__(None, None, None)

    # A precomputed source list can't be un-computed once it's already an
    # argument, so the only way to guarantee no call ever acts on stale
    # information is to never even *resolve* the source set until the lock
    # is held -- proven here by showing the resolver is never invoked at
    # all when the lock is contended.
    assert calls == []


def test_render_local_cache_resolves_sources_exactly_once_when_uncontended(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    calls: list[int] = []

    def discover() -> list[object]:
        calls.append(1)
        return [source]

    result = projections.render_local_cache(repo, discover)

    assert calls == [1]
    assert result.blocking == 0


def test_render_local_cache_refuses_to_write_a_git_tracked_destination(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    # Simulate the exact hazard: the *.local.instructions.md ignore rule
    # was never adopted, so this file got committed like any other.
    local_path.parent.mkdir(parents=True)
    tracked = "Accidentally committed before .gitignore existed.\n" * 200
    local_path.write_text(tracked, encoding="utf-8")
    _git_commit_all(repo, "accidentally commit a local cache file")

    result = projections.render_local_cache(repo, lambda: [source])

    assert any(
        finding.check == "projection-local-cache-tracked" for finding in result.findings
    )
    assert result.changed == []
    assert local_path.read_text(encoding="utf-8") == tracked


def test_render_local_cache_never_deletes_a_git_tracked_stale_sibling(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.parent.mkdir(parents=True)
    # A real local-cache render's own bytes (owned marker, no
    # self-referential preamble -- see render_projection's docstring), but
    # this copy got committed -- the reconciliation pass must never delete
    # a git-tracked file, even one it can otherwise prove it owns.
    rendered = projections.render_projection(
        projections._load_specs(repo, [source], projections.Result(operation="t"))[0][
            0
        ],
        include_prefer_local=False,
    )
    local_path.write_bytes(rendered.content)
    _git_commit_all(repo, "accidentally commit a genuine-looking local cache")

    result = projections.render_local_cache(repo, lambda: [])

    assert any(
        finding.check == "projection-local-cache-tracked" for finding in result.findings
    )
    assert local_path.exists()


def test_render_local_cache_treats_inconclusive_git_check_as_tracked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    def broken_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "rev-parse" in args[0]:
            return subprocess.CompletedProcess(args[0], 0, stdout=b"true\n", stderr=b"")
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr(projections.subprocess, "run", broken_run)

    result = projections.render_local_cache(repo, lambda: [source])

    # A real git working tree whose tracked-files query itself failed must
    # be treated exactly like "tracked" -- never like "confirmed
    # untracked" -- so nothing gets written on the strength of a broken
    # check.
    assert any(
        finding.check == "projection-local-cache-tracked" for finding in result.findings
    )
    assert result.changed == []
    local_path = (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    )
    assert not local_path.exists()


def test_render_local_cache_reports_discovery_failures_without_raising(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    def broken_discover() -> list[object]:
        raise ValueError("repository settings are malformed")

    result = projections.render_local_cache(repo, broken_discover)

    assert any(
        finding.check == "projection-local-cache-discovery"
        for finding in result.findings
    )
    assert result.changed == []


def test_render_local_cache_files_excluded_from_checked_in_orphan_scan(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    sync_result = projections.sync_repository(repo, [source])
    assert sync_result.blocking == 0
    local_result = projections.render_local_cache(repo, lambda: [source])
    assert local_result.blocking == 0

    lock = _lock(repo)
    scan_result = projections.scan_repository(repo, [source])

    assert not any(
        finding.check == "projection-orphan-file" for finding in scan_result.findings
    )
    assert lock["projections"]


def test_orphan_scan_still_excludes_local_cache_file_in_an_untracked_git_repo(
    tmp_path: Path,
) -> None:
    """The exclusion must still hold once a repo *does* have git, so long as
    the ``.local.instructions.md`` file itself is genuinely untracked (the
    adopted-the-convention case this mechanism is built for)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    _git_commit_all(repo, "commit the checked-in projection")

    local_path = (
        repo
        / ".github"
        / "instructions"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.write_bytes(_projection(repo).read_bytes())
    # Deliberately left untracked (no git add/commit) -- this is the
    # adopted-the-convention case the suffix exclusion exists for.

    scan_result = projections.scan_repository(repo)

    assert not any(
        finding.check == "projection-orphan-file" for finding in scan_result.findings
    )


def test_orphan_scan_flags_a_git_tracked_local_cache_file_instead_of_hiding_it(
    tmp_path: Path,
) -> None:
    """A stray ``*.local.instructions.md`` file committed before (or
    without) the ``.gitignore`` convention being adopted must never be
    silently excluded from the orphan scan merely because of its suffix."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    _git_commit_all(repo, "commit the checked-in projection")

    local_path = (
        repo
        / ".github"
        / "instructions"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.write_bytes(_projection(repo).read_bytes())
    _git_commit_all(repo, "accidentally commit a local cache file")

    scan_result = projections.scan_repository(repo)

    assert any(
        finding.check == "projection-orphan-file" for finding in scan_result.findings
    )


def test_orphan_scan_treats_inconclusive_git_check_as_not_excludable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    _git_commit_all(repo, "commit the checked-in projection")

    local_path = (
        repo
        / ".github"
        / "instructions"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.write_bytes(_projection(repo).read_bytes())
    # Left untracked -- an inconclusive check must never be treated as
    # "confirmed untracked" merely because it also happens to be true here.

    def broken_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        if "rev-parse" in args[0]:
            return subprocess.CompletedProcess(args[0], 0, stdout=b"true\n", stderr=b"")
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr(projections.subprocess, "run", broken_run)

    scan_result = projections.scan_repository(repo)

    assert any(
        finding.check == "projection-orphan-file" for finding in scan_result.findings
    )


def test_orphan_scan_distinguishes_a_failed_probe_from_a_confirmed_non_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real git working tree whose ``rev-parse`` probe itself fails to
    complete (timeout, transient subprocess error) must never be treated
    like a confirmed plain, non-git directory -- that would silently hide
    a tracked local-cache file from the orphan scan. Only a *completed*
    probe reporting "not a work tree", or a genuinely missing ``git``
    binary (``FileNotFoundError``), may be treated that way."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_git_repo(repo)
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    _git_commit_all(repo, "commit the checked-in projection")

    local_path = (
        repo
        / ".github"
        / "instructions"
        / "policy"
        / "fallback.local.instructions.md"
    )
    local_path.write_bytes(_projection(repo).read_bytes())
    _git_commit_all(repo, "accidentally commit a local cache file")

    def broken_rev_parse(*args: Any, **kwargs: Any) -> None:
        raise subprocess.TimeoutExpired(cmd="git", timeout=5)

    monkeypatch.setattr(projections.subprocess, "run", broken_rev_parse)

    scan_result = projections.scan_repository(repo)

    assert any(
        finding.check == "projection-orphan-file" for finding in scan_result.findings
    )


def test_resolve_git_tracked_paths_treats_missing_git_binary_as_not_applicable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuinely missing ``git`` binary is the one case kept as "not
    applicable" (``inconclusive=False``, matching the plain-directory
    case) rather than inconclusive -- it can never itself be a transient
    failure *of* an existing repository."""

    def missing_git(*args: Any, **kwargs: Any) -> None:
        raise FileNotFoundError("git")

    monkeypatch.setattr(projections.subprocess, "run", missing_git)

    tracked, inconclusive = projections._resolve_git_tracked_paths(
        tmp_path, ["some/file.local.instructions.md"]
    )

    assert tracked == set()
    assert inconclusive is False


def test_sync_safely_creates_then_updates_projection_and_lock(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")

    created = projections.sync_repository(repo, [source])
    original = _projection(repo).read_bytes()
    initial_lock = _lock(repo)

    assert created.blocking == 0
    assert created.changed == [
        ".github/instructions/policy/fallback.instructions.md",
        ".github/copilot/context-fallbacks/policy/fallback.md",
    ]
    assert created.lock_updated is True
    assert initial_lock["schema"] == projections.LOCK_SCHEMA
    assert initial_lock["version"] == projections.LOCK_VERSION

    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy", "version": "1.0.1"}),
        encoding="utf-8",
    )
    template = plugin / "instructions" / "fallback.instructions.md"
    template.write_text(
        '---\napplyTo: "**"\n---\n\n# Fallback\n\nUpdated policy.\n',
        encoding="utf-8",
        newline="\n",
    )
    updated = projections.sync_repository(repo, [source])

    assert updated.blocking == 0
    assert _projection(repo).read_bytes() != original
    assert _lock(repo)["projections"][0]["pluginVersion"] == "1.0.1"

    unchanged = projections.sync_repository(repo, [source])
    assert unchanged.blocking == 0
    assert unchanged.changed == []
    assert unchanged.unchanged == [
        ".github/instructions/policy/fallback.instructions.md"
    ]
    assert unchanged.lock_updated is False


@pytest.mark.parametrize(
    "mutation",
    [
        "unmarked",
        "local-body",
        "malformed-marker",
        "missing-lock",
        "different-owner",
    ],
)
def test_sync_refuses_unsafe_overwrite_cases(
    tmp_path: Path,
    mutation: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    destination = _projection(repo)
    if mutation == "unmarked":
        destination.parent.mkdir(parents=True)
        destination.write_text("repository-owned\n", encoding="utf-8")
    else:
        assert projections.sync_repository(repo, [source]).blocking == 0
        if mutation == "local-body":
            destination.write_text(
                destination.read_text(encoding="utf-8") + "\nlocal edit\n",
                encoding="utf-8",
            )
        elif mutation == "malformed-marker":
            text = destination.read_text(encoding="utf-8")
            destination.write_text(
                text.replace(
                    projections.MARKER_PREFIX,
                    projections.MARKER_PREFIX + "{bad ",
                    1,
                ),
                encoding="utf-8",
            )
        elif mutation == "missing-lock":
            (
                repo / ".github" / "copilot" / "context-projections.json"
            ).unlink()
        elif mutation == "different-owner":
            lock = _lock(repo)
            lock["projections"][0]["plugin"] = "other@market"
            (
                repo / ".github" / "copilot" / "context-projections.json"
            ).write_text(json.dumps(lock), encoding="utf-8")

    result = projections.sync_repository(repo, [source])

    assert result.blocking > 0
    assert result.changed == []


def test_sync_refuses_destination_symlink_or_reparse_point(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    instructions = repo / ".github" / "instructions"
    instructions.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        instructions.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    result = projections.sync_repository(repo, [source])

    assert result.blocking > 0
    assert not (outside / "policy" / "fallback.instructions.md").exists()


def test_sync_and_scan_refuse_dangling_lock_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    lock_path = repo / ".github" / "copilot" / "context-projections.json"
    lock_path.parent.mkdir(parents=True)
    try:
        lock_path.symlink_to(tmp_path / "missing-lock-target")
    except OSError:
        pytest.skip("symlink creation is unavailable")

    synced = projections.sync_repository(repo, [source])
    scanned = projections.scan_repository(repo)

    assert synced.blocking > 0
    assert synced.changed == []
    assert scanned.blocking > 0
    assert not _projection(repo).exists()


def test_sync_refuses_dangling_declaration_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")
    declaration = plugin / "instruction-projections.json"
    declaration.unlink()
    try:
        declaration.symlink_to(tmp_path / "missing-declaration")
    except OSError:
        pytest.skip("symlink creation is unavailable")

    result = projections.sync_repository(repo, [source])

    assert any(
        finding.check == "projection-declaration"
        and finding.severity == projections.BLOCKING
        for finding in result.findings
    )
    assert result.changed == []


def test_sync_skips_partial_enabled_plugin_payload_when_not_participating(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    partial = tmp_path / "installed" / "market" / "policy"
    partial.mkdir(parents=True)
    source = _source(partial, "market", "policy")

    result = projections.sync_repository(repo, [source])

    # This enabled plugin declares no instruction-projections.json and has
    # never been locked, so an unreadable manifest is not a projection-stack
    # problem -- it simply is not a participant.
    assert result.blocking == 0
    assert result.changed == []


def test_sync_blocks_partial_enabled_plugin_payload_with_declaration(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    partial = tmp_path / "installed" / "market" / "policy"
    partial.mkdir(parents=True)
    (partial / "instruction-projections.json").write_text(
        json.dumps(
            {
                "schema": projections.DECLARATION_SCHEMA,
                "version": projections.DECLARATION_VERSION,
                "projections": [
                    {
                        "id": "fallback",
                        "template": "instructions/fallback.instructions.md",
                        "destination": (
                            ".github/instructions/policy/fallback.instructions.md"
                        ),
                        "customizationKind": "instructions",
                        "applyTo": "**",
                        "legacyMarkers": [],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    source = _source(partial, "market", "policy")

    result = projections.sync_repository(repo, [source])

    # A visible declaration means this plugin actively claims participation,
    # so its unreadable manifest is still blocking even without a prior lock.
    assert any(
        finding.check == "projection-source-unavailable"
        and finding.severity == projections.BLOCKING
        for finding in result.findings
    )
    assert result.changed == []


@pytest.mark.parametrize(
    "manifest_relative",
    [
        Path("plugin.json"),
        Path(".claude-plugin/plugin.json"),
    ],
)
def test_nonparticipating_available_plugin_is_not_projection_validated(
    tmp_path: Path,
    manifest_relative: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin = tmp_path / "installed" / "market" / "policy"
    manifest = plugin / manifest_relative
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps({"name": "policy", "version": "1.0.0-beta.1"}),
        encoding="utf-8",
    )
    source = _source(plugin, "market", "policy")

    result = projections.sync_repository(repo, [source])

    assert result.blocking == 0
    assert result.declared == 0
    assert result.changed == []


def test_projection_participant_supports_legacy_manifest_layout(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")
    root_manifest = plugin / "plugin.json"
    legacy_manifest = plugin / ".claude-plugin" / "plugin.json"
    legacy_manifest.parent.mkdir()
    root_manifest.replace(legacy_manifest)

    result = projections.sync_repository(repo, [source])

    assert result.blocking == 0
    assert result.declared == 1
    assert _projection(repo).is_file()


def test_sync_refuses_symlinked_repository_root(tmp_path: Path) -> None:
    real_repo = tmp_path / "real-repo"
    real_repo.mkdir()
    linked_repo = tmp_path / "linked-repo"
    try:
        linked_repo.symlink_to(real_repo, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    result = projections.sync_repository(linked_repo, [source])

    assert any(
        finding.check == "projection-root"
        and finding.severity == projections.BLOCKING
        for finding in result.findings
    )


def test_cli_preserves_symlinked_repository_root_for_refusal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    real_repo = tmp_path / "real-repo"
    real_repo.mkdir()
    linked_repo = tmp_path / "linked-repo"
    try:
        linked_repo.symlink_to(real_repo, target_is_directory=True)
    except OSError:
        pytest.skip("symlink creation is unavailable")

    exit_code = manager.main(["scan", str(linked_repo), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["findings"][0]["check"] == "projection-root"


def test_offline_scan_validates_marker_lock_and_orphans(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    clean = projections.scan_repository(repo)
    assert clean.blocking == 0

    orphan = (
        repo
        / ".github"
        / "instructions"
        / "orphan"
        / "orphan.instructions.md"
    )
    orphan.parent.mkdir()
    orphan.write_bytes(_projection(repo).read_bytes())
    orphaned = projections.scan_repository(repo)
    assert any(
        finding.check == "projection-orphan-file"
        for finding in orphaned.findings
    )

    lock_path = repo / ".github" / "copilot" / "context-projections.json"
    lock_path.write_text('{"schema":"wrong"}\n', encoding="utf-8")
    malformed = projections.scan_repository(repo)
    assert any(
        finding.check == "projection-lock"
        and finding.severity == projections.BLOCKING
        for finding in malformed.findings
    )


def test_current_source_update_is_advisory_until_sync(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    original = _projection(repo).read_bytes()
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy", "version": "2.0.0"}),
        encoding="utf-8",
    )

    result = projections.scan_repository(repo, [source])

    assert result.blocking == 0
    assert any(
        finding.check == "projection-source-update"
        and finding.severity == projections.WARNING
        for finding in result.findings
    )
    assert _projection(repo).read_bytes() == original


def test_duplicate_sources_destinations_and_overlap_are_reported(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    duplicate_entries = [
        {
            "id": "same",
            "template": "instructions/fallback.instructions.md",
            "destination": (
                ".github/instructions/policy/first.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
        {
            "id": "same",
            "template": "instructions/fallback.instructions.md",
            "destination": (
                ".github/instructions/policy/first.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        },
    ]
    _plugin, duplicate_source = _write_plugin(
        tmp_path, "market", "policy", entries=duplicate_entries
    )
    duplicate_result = projections.scan_repository(repo, [duplicate_source])
    assert any(
        finding.check == "projection-duplicate-source"
        for finding in duplicate_result.findings
    )
    assert any(
        finding.check == "projection-duplicate-destination"
        for finding in duplicate_result.findings
    )

    _one, first = _write_plugin(tmp_path, "market", "first")
    _two, second = _write_plugin(tmp_path, "market", "second")
    overlap = projections.scan_repository(repo, [first, second])
    assert any(
        finding.check == "projection-overlap"
        and finding.severity == projections.WARNING
        for finding in overlap.findings
    )


@pytest.mark.parametrize(
    "filename",
    [
        "AUX.instructions.md",
        "bad?.instructions.md",
        "trailing.instructions.md.",
    ],
)
def test_declarations_reject_nonportable_destinations(
    tmp_path: Path,
    filename: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries = [
        {
            "id": "fallback",
            "template": "instructions/fallback.instructions.md",
            "destination": f".github/instructions/policy/{filename}",
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
    ]
    _plugin, source = _write_plugin(
        tmp_path, "market", "policy", entries=entries
    )

    result = projections.sync_repository(repo, [source])

    assert any(
        finding.check == "projection-declaration"
        and "portable filesystem components" in finding.message
        for finding in result.findings
    )


def test_declarations_reject_casefolded_destination_collisions(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries: list[dict[str, Any]] = [
        {
            "id": source_id,
            "template": "instructions/fallback.instructions.md",
            "destination": (
                f".github/instructions/policy/{filename}.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
        for source_id, filename in (
            ("upper", "Fallback"),
            ("lower", "fallback"),
        )
    ]
    _plugin, source = _write_plugin(
        tmp_path, "market", "policy", entries=entries
    )

    result = projections.sync_repository(repo, [source])

    assert any(
        finding.check == "projection-duplicate-destination"
        and finding.severity == projections.BLOCKING
        for finding in result.findings
    )
    assert result.changed == []


@pytest.mark.parametrize("failure_call", [2, 3])
def test_sync_rolls_back_projection_transaction_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_call: int,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries: list[dict[str, Any]] = [
        {
            "id": source_id,
            "template": "instructions/fallback.instructions.md",
            "destination": (
                f".github/instructions/policy/{source_id}.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
        for source_id in ("first", "second")
    ]
    plugin, source = _write_plugin(
        tmp_path, "market", "policy", entries=entries
    )
    assert projections.sync_repository(repo, [source]).blocking == 0
    paths = [
        repo
        / ".github"
        / "instructions"
        / "policy"
        / f"{source_id}.instructions.md"
        for source_id in ("first", "second")
    ]
    lock_path = repo / ".github" / "copilot" / "context-projections.json"
    before = {path: path.read_bytes() for path in [*paths, lock_path]}
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy", "version": "2.0.0"}),
        encoding="utf-8",
    )
    original_atomic_write = projections._atomic_write
    calls = 0

    def fail_once(path: Path, content: bytes) -> None:
        nonlocal calls
        calls += 1
        if calls == failure_call:
            raise OSError("injected transaction failure")
        original_atomic_write(path, content)

    monkeypatch.setattr(projections, "_atomic_write", fail_once)

    result = projections.sync_repository(repo, [source])

    assert result.blocking > 0
    assert result.changed == []
    assert {path: path.read_bytes() for path in before} == before


def test_sync_preserves_edit_made_after_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0
    destination = _projection(repo)
    lock_before = (
        repo / ".github" / "copilot" / "context-projections.json"
    ).read_bytes()
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy", "version": "2.0.0"}),
        encoding="utf-8",
    )
    original_transaction = projections._transactional_write
    local_edit = b"concurrent local edit\n"

    def edit_before_commit(changes: Any, **kwargs: Any) -> None:
        destination.write_bytes(local_edit)
        original_transaction(changes, **kwargs)

    monkeypatch.setattr(
        projections, "_transactional_write", edit_before_commit
    )

    result = projections.sync_repository(repo, [source])

    assert result.blocking > 0
    assert result.changed == []
    assert destination.read_bytes() == local_edit
    assert (
        repo / ".github" / "copilot" / "context-projections.json"
    ).read_bytes() == lock_before


def test_rollback_does_not_overwrite_a_concurrent_edit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    entries: list[dict[str, Any]] = [
        {
            "id": source_id,
            "template": "instructions/fallback.instructions.md",
            "destination": (
                f".github/instructions/policy/{source_id}.instructions.md"
            ),
            "customizationKind": "instructions",
            "applyTo": "**",
            "legacyMarkers": [],
        }
        for source_id in ("first", "second")
    ]
    plugin, source = _write_plugin(
        tmp_path, "market", "policy", entries=entries
    )
    assert projections.sync_repository(repo, [source]).blocking == 0
    first = (
        repo
        / ".github"
        / "instructions"
        / "policy"
        / "first.instructions.md"
    )
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy", "version": "2.0.0"}),
        encoding="utf-8",
    )
    original_atomic_write = projections._atomic_write
    local_edit = b"concurrent local edit\n"
    second = first.with_name("second.instructions.md")

    def fail_after_edit(path: Path, content: bytes) -> None:
        if path == second:
            first.write_bytes(local_edit)
            raise OSError("injected transaction failure")
        original_atomic_write(path, content)

    monkeypatch.setattr(projections, "_atomic_write", fail_after_edit)

    result = projections.sync_repository(repo, [source])

    assert result.blocking > 0
    assert first.read_bytes() == local_edit
    assert any("rollback also failed" in finding.message for finding in result.findings)


def test_template_budget_blocks_but_selector_aggregate_is_advisory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, oversized = _write_plugin(
        tmp_path,
        "market",
        "large",
        body="x" * projections.MAX_TEMPLATE_BYTES + "\n",
    )
    file_result = projections.sync_repository(repo, [oversized])
    assert any(
        finding.check == "projection-declaration"
        and finding.severity == projections.BLOCKING
        for finding in file_result.findings
    )

    aggregate_repo = tmp_path / "aggregate-repo"
    aggregate_repo.mkdir()
    sources = [
        _write_plugin(
            tmp_path,
            "aggregate-market",
            f"policy-{index}",
            body="x" * 2700 + "\n",
        )[1]
        for index in range(16)
    ]
    aggregate_result = projections.sync_repository(aggregate_repo, sources)
    assert aggregate_result.blocking == 0
    assert len(aggregate_result.changed) == 2 * len(sources)
    assert aggregate_result.lock_updated
    assert any(
        finding.check == "projection-aggregate-budget"
        and finding.severity == projections.WARNING
        and "aggregate" in finding.message
        and "over by" in finding.message
        for finding in aggregate_result.findings
    )


def test_local_cache_advisory_budgets_leave_checked_in_scan_strict(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    sources = [
        _write_plugin(
            tmp_path, "market", f"policy-{index}",
            body="x" * 3700 + "\n",
        )[1]
        for index in range(4)
    ]
    specs, _ = projections._load_specs(repo, sources, projections.Result("test"))
    rendered = [
        projections.render_projection(replace(spec, delivery_mode="inline"))
        for spec in specs
    ]
    # A checked-in oversized stack must still be audited even if a prior
    # writer bypassed sync's admission gate.
    for projection in rendered:
        path = repo / projection.spec.destination
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(projection.content)
    lock_path = repo.joinpath(*projections.LOCK_RELATIVE.parts)
    lock_path.parent.mkdir(parents=True)
    lock_path.write_bytes(projections._canonical_json(
        {
            "schema": projections.LOCK_SCHEMA,
            "version": projections.LOCK_VERSION,
            "projections": [p.lock_entry() for p in rendered],
        },
        pretty=True,
    ))
    checked_in = [_projection(repo, f"policy-{i}") for i in range(4)]
    before = lock_path.read_bytes(), [p.read_bytes() for p in checked_in]
    audit = projections.scan_repository(repo, sources)
    assert sum(f.check == "projection-budget" for f in audit.findings) == 4
    assert audit.blocking == 4
    assert any(
        f.check == "projection-aggregate-budget" and f.severity == projections.WARNING
        for f in audit.findings
    )
    sync = projections.sync_repository(repo, sources)
    assert sync.blocking > 0
    assert sync.changed == []
    local = projections.render_local_cache(repo, lambda: sources)
    assert local.blocking == 0
    assert len(local.changed) == 4
    assert sum(
        f.check == "projection-local-cache-budget"
        and f.severity == projections.WARNING for f in local.findings
    ) == 1
    assert (lock_path.read_bytes(), [p.read_bytes() for p in checked_in]) == before


def _write_budget_config(repo: Path, payload: object) -> None:
    config_path = repo.joinpath(*projections.CONFIG_RELATIVE.parts)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(payload), encoding="utf-8")


def test_repository_config_raises_the_aggregate_budget(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_budget_config(
        repo,
        {
            "schema": projections.CONFIG_SCHEMA,
            "version": projections.CONFIG_VERSION,
            "maxAggregateBytes": 20 * 1024,
        },
    )
    sources = [
        _write_plugin(
            tmp_path,
            "aggregate-market",
            f"policy-{index}",
            body="x" * 2700 + "\n",
        )[1]
        for index in range(12)
    ]

    result = projections.sync_repository(repo, sources)

    total = sum(
        _projection(repo, f"policy-{index}").stat().st_size
        for index in range(12)
    )
    assert projections.MAX_AGGREGATE_BYTES < total <= 20 * 1024
    assert not any(
        finding.check in {"projection-budget", "projection-aggregate-budget"}
        for finding in result.findings
    )
    assert result.blocking == 0


def test_repository_config_can_lower_the_aggregate_budget(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_budget_config(
        repo,
        {
            "schema": projections.CONFIG_SCHEMA,
            "version": projections.CONFIG_VERSION,
            "maxAggregateBytes": projections.MIN_AGGREGATE_BYTES,
        },
    )
    sources = [
        _write_plugin(
            tmp_path,
            "lower-market",
            f"policy-{index}",
            body="x" * 2700 + "\n",
        )[1]
        for index in range(10)
    ]

    result = projections.sync_repository(repo, sources)

    assert any(
        finding.check == "projection-aggregate-budget"
        and finding.severity == projections.WARNING
        and "aggregate" in finding.message
        and str(projections.MIN_AGGREGATE_BYTES) in finding.message
        for finding in result.findings
    )
    assert result.blocking == 0


def test_over_budget_plugin_update_and_adoption_reproject_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    sources = [
        _write_plugin(
            tmp_path, "market", f"policy-{index}", body="x" * 2700 + "\n",
        )[1]
        for index in range(16)
    ]
    monkeypatch.setattr(
        manager, "discover_enabled_sources", lambda *args, **kwargs: sources,
    )
    assert manager.main(["sync", str(repo), "--json"]) == 0
    initial = json.loads(capsys.readouterr().out)
    assert initial["blocking"] == 0
    assert len(initial["changed"]) == 2 * len(sources)
    assert any(
        f["check"] == "projection-aggregate-budget"
        and f["severity"] == projections.WARNING for f in initial["findings"]
    )

    plugin = sources[0].payload_root
    template = plugin / "instructions" / "fallback.instructions.md"
    template.write_text(
        '---\napplyTo: "**"\n---\n\n# Updated policy\n\n' + "y" * 2700 + "\n",
        encoding="utf-8",
    )
    (plugin / "plugin.json").write_text(
        json.dumps({"name": "policy-0", "version": "1.0.1"}), encoding="utf-8",
    )
    sources.append(_write_plugin(tmp_path, "market", "new-policy")[1])
    assert manager.main(["sync", str(repo), "--json"]) == 0
    updated = json.loads(capsys.readouterr().out)
    assert len(updated["changed"]) == 4
    assert b"Updated policy" in (
        repo / projections.delivery.fallback_destination(
            _projection(repo, "policy-0").relative_to(repo).as_posix()
        )
    ).read_bytes()
    entries = {entry["destination"]: entry for entry in _lock(repo)["projections"]}
    updated_path = _projection(repo, "policy-0").relative_to(repo).as_posix()
    assert entries[updated_path]["pluginVersion"] == "1.0.1"
    assert _projection(repo, "new-policy").exists()
    assert manager.main(["scan", str(repo), "--json"]) == 0
    audit = json.loads(capsys.readouterr().out)
    assert audit["blocking"] == 0
    assert audit["findings"][0]["check"] == "projection-aggregate-budget"

    owned = _projection(repo, "policy-0")
    owned.write_bytes(owned.read_bytes() + b"unreviewed local edit\n")
    before = owned.read_bytes(), (repo / projections.LOCK_RELATIVE).read_bytes()
    assert manager.main(["sync", str(repo), "--json"]) == 1
    refused = json.loads(capsys.readouterr().out)
    assert refused["blocking"] > 0
    assert refused["changed"] == []
    assert (owned.read_bytes(), (repo / projections.LOCK_RELATIVE).read_bytes()) == before


@pytest.mark.parametrize(
    "payload",
    [
        {"maxAggregateBytes": 20480},
        {
            "schema": "wrong-schema",
            "version": 1,
            "maxAggregateBytes": 20480,
        },
        {
            "schema": "copilot-extensions.instruction-projections-config",
            "version": 2,
            "maxAggregateBytes": 20480,
        },
        {
            "schema": "copilot-extensions.instruction-projections-config",
            "version": 1,
            "maxAggregateBytes": "20480",
        },
        {
            "schema": "copilot-extensions.instruction-projections-config",
            "version": 1,
            "maxAggregateBytes": 1,
        },
        {
            "schema": "copilot-extensions.instruction-projections-config",
            "version": 1,
            "maxAggregateBytes": 999999,
        },
        {
            "schema": "copilot-extensions.instruction-projections-config",
            "version": 1,
            "maxAggregateBytes": True,
        },
    ],
)
def test_malformed_or_out_of_range_config_is_blocking_and_uses_default(
    tmp_path: Path, payload: dict[str, Any]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_budget_config(repo, payload)
    sources = [
        _write_plugin(
            tmp_path,
            "aggregate-market",
            f"policy-{index}",
            body="x" * 2700 + "\n",
        )[1]
        for index in range(16)
    ]

    result = projections.sync_repository(repo, sources)

    assert result.blocking > 0
    assert result.changed == []
    assert any(
        finding.check == "projection-config" and finding.severity == projections.BLOCKING
        for finding in result.findings
    )
    assert any(
        finding.check == "projection-aggregate-budget"
        and finding.severity == projections.WARNING
        and str(projections.MAX_AGGREGATE_BYTES) in finding.message
        for finding in result.findings
    )


def test_absent_config_uses_default_budget_unaffected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    result = projections._load_aggregate_budget(repo, projections.Result(operation="scan"))
    assert result == projections.MAX_AGGREGATE_BYTES


@pytest.mark.parametrize(
    "dynamic",
    [
        "Session 123e4567-e89b-12d3-a456-426614174000\n",
        "Read ${HOME} before acting.\n",
        "Read ~/.copilot/session-state/<id>/files/policy.md.\n",
        "Read C:\\Users\\example\\.copilot\\installed-plugins\\policy.\n",
    ],
)
def test_declarations_reject_dynamic_or_session_specific_content(
    tmp_path: Path,
    dynamic: str,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(
        tmp_path, "market", "policy", body=dynamic
    )

    result = projections.scan_repository(repo, [source])

    assert any(
        finding.check == "projection-declaration"
        and "forbidden dynamic content" in finding.message
        for finding in result.findings
    )


def test_legacy_managed_region_is_actionable_but_not_deleted(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = (
        "<!-- policy:static-fallback:start -->\n"
        "Old fallback.\n"
        "<!-- policy:static-fallback:end -->\n"
    )
    (repo / "AGENTS.md").write_text(legacy, encoding="utf-8")
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    result = projections.sync_repository(repo, [source])

    assert result.blocking == 0
    assert any(
        finding.check == "projection-legacy-region"
        and finding.severity == projections.WARNING
        for finding in result.findings
    )
    assert (repo / "AGENTS.md").read_text(encoding="utf-8") == legacy


def test_legacy_scan_prunes_dependency_and_build_trees(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = (
        "<!-- policy:static-fallback:start -->\n"
        "Vendored fallback.\n"
        "<!-- policy:static-fallback:end -->\n"
    )
    for directory in ("node_modules", "vendor", "build", ".test-venvs"):
        agents = repo / directory / "package" / "AGENTS.md"
        agents.parent.mkdir(parents=True)
        agents.write_text(legacy, encoding="utf-8")
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    result = projections.sync_repository(repo, [source])

    assert result.blocking == 0
    assert not any(
        finding.check == "projection-legacy-region"
        for finding in result.findings
    )


def test_existing_scanner_includes_projection_findings_and_inventory(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")

    report = scanner.run(repo, [source])

    assert any(
        finding.check == "projection-missing"
        and finding.severity == projections.BLOCKING
        for finding in report.findings
    )
    assert report.instruction_projections is not None
    assert report.instruction_projections["schema"] == projections.RESULT_SCHEMA
    assert report.instruction_projections["declared"] == 1


def test_orphaned_lock_is_reported_when_enabled_sources_no_longer_declare_it(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(tmp_path, "market", "policy")
    assert projections.sync_repository(repo, [source]).blocking == 0

    result = projections.scan_repository(repo, [])

    assert any(
        finding.check == "projection-orphan-lock"
        and finding.severity == projections.WARNING
        for finding in result.findings
    )


def test_repository_projection_discovery_excludes_user_only_plugins(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    installed = tmp_path / "installed"
    _write_plugin(installed, "market", "repo-policy")
    _write_plugin(installed, "market", "user-policy")
    repo_settings = repo / ".github" / "copilot" / "settings.json"
    repo_settings.parent.mkdir(parents=True)
    repo_settings.write_text(
        json.dumps(
            {"enabledPlugins": {"repo-policy@market": True}}
        ),
        encoding="utf-8",
    )
    (repo_settings.parent / "settings.local.json").write_text(
        json.dumps(
            {"enabledPlugins": {"user-policy@market": True}}
        ),
        encoding="utf-8",
    )
    claude_settings = repo / ".claude" / "settings.local.json"
    claude_settings.parent.mkdir(parents=True)
    claude_settings.write_text(
        json.dumps(
            {"enabledPlugins": {"user-policy@market": True}}
        ),
        encoding="utf-8",
    )
    user_settings = home / ".copilot" / "settings.json"
    user_settings.parent.mkdir(parents=True)
    user_settings.write_text(
        json.dumps(
            {"enabledPlugins": {"user-policy@market": True}}
        ),
        encoding="utf-8",
    )

    sources = projections.discover_enabled_sources(
        repo,
        installed_root=installed,
        home=home,
        require_trust=False,
    )

    assert [source.origin for source in sources] == ["market/repo-policy"]


def test_cli_sync_reads_committed_settings_without_folder_trust(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    installed = tmp_path / "installed"
    _write_plugin(installed, "market", "policy")
    settings = repo / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"enabledPlugins": {"policy@market": True}}),
        encoding="utf-8",
    )

    exit_code = manager.main(
        [
            "sync",
            str(repo),
            "--installed-root",
            str(installed),
            "--json",
        ]
    )
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 0
    assert payload["declared"] == 1
    assert _projection(repo).is_file()


def test_integrated_scanner_reads_projection_settings_without_folder_trust(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    marketplace_root = repo / "payloads" / "market"
    _write_plugin(repo / "payloads", "market", "policy")
    marketplace_manifest = (
        marketplace_root / ".claude-plugin" / "marketplace.json"
    )
    marketplace_manifest.parent.mkdir()
    marketplace_manifest.write_text(
        json.dumps(
            {
                "name": "market",
                "plugins": [{"name": "policy", "source": "policy"}],
            }
        ),
        encoding="utf-8",
    )
    settings = repo / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps(
            {
                "enabledPlugins": {"policy@market": True},
                "extraKnownMarketplaces": {
                    "market": {
                        "source": {
                            "source": "directory",
                            "path": "payloads/market",
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    exit_code = scanner.main(
        [str(repo), "--from-settings", "--strict", "--json"]
    )
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["instruction_projections"]["declared"] == 1
    assert any(
        finding["check"] == "projection-missing"
        and finding["severity"] == projections.BLOCKING
        for finding in payload["findings"]
    )


def test_cli_sync_blocks_malformed_committed_settings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    settings = repo / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{", encoding="utf-8")

    exit_code = manager.main(["sync", str(repo), "--json"])
    payload = json.loads(capsys.readouterr().out)

    assert exit_code == 1
    assert payload["findings"][0]["check"] == "projection-settings"


def test_manager_forwards_agent_worktrees_path_to_discover_enabled_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`manage-instruction-projections.py`'s `--agent-worktrees-path` must
    reach `discover_enabled_sources()` -- a second, independent CLI boundary
    from `scan-customizations.py`'s own forwarding."""
    import shutil
    import subprocess

    other_repo = tmp_path / "other-repo-checkout"
    marketplace_root = other_repo / ".ai"
    _write_plugin(marketplace_root, "other-marketplace", "cap")
    (marketplace_root / ".claude-plugin" / "marketplace.json").parent.mkdir(
        parents=True, exist_ok=True
    )
    (marketplace_root / ".claude-plugin" / "marketplace.json").write_text(
        json.dumps({
            "name": "other-marketplace",
            "plugins": [{"name": "cap", "source": "cap"}],
        }),
        encoding="utf-8",
    )

    commands: list[list[str]] = []

    def fake_which(name: str) -> str | None:
        if name == "agent-worktrees":
            return str(tmp_path / "wrong-cell" / "agent-worktrees")
        return None

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(
            argv, 0, stdout=f"{other_repo}\n", stderr="",
        )

    monkeypatch.setattr(shutil, "which", fake_which)
    monkeypatch.setattr(subprocess, "run", fake_run)

    repo = tmp_path / "repo"
    repo.mkdir()
    settings = repo / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "enabledPlugins": {"cap@other-marketplace": True},
        "extraKnownMarketplaces": {
            "other-marketplace": {
                "source": {
                    "source": "agent-worktrees-repo",
                    "repo": "other-repo-alias",
                },
            },
        },
    }), encoding="utf-8")

    resolved = str(tmp_path / "right-cell" / "agent-worktrees")
    manager.main([
        "sync", str(repo), "--json", "--agent-worktrees-path", resolved,
    ])

    assert commands, "agent-worktrees-repo resolution was never attempted"
    assert all(c[0] == resolved for c in commands), commands


def test_sync_skips_unavailable_enabled_plugin_payload_when_not_participating(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    missing = tmp_path / "installed" / "market" / "policy"
    source = _source(missing, "market", "policy")

    result = projections.sync_repository(repo, [source])

    # No declaration was ever visible for this plugin and it has never been
    # locked, so its payload being entirely unresolvable is not itself a
    # projection-stack problem.
    assert result.blocking == 0
    assert result.changed == []


def test_scan_blocks_when_a_locked_plugin_payload_becomes_unavailable(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    plugin, source = _write_plugin(tmp_path, "market", "policy")
    synced = projections.sync_repository(repo, [source])
    assert synced.blocking == 0
    assert synced.changed == [
        ".github/instructions/policy/fallback.instructions.md",
        ".github/copilot/context-fallbacks/policy/fallback.md",
    ]

    # The plugin's payload has since vanished (e.g. uninstalled, or its
    # source can no longer be resolved from this settings layer) while its
    # projection is still locked in this repository -- that is a regression
    # that must still block, unlike a never-locked, non-participating plugin.
    vanished_source = _source(tmp_path / "gone" / "market" / "policy", "market", "policy")

    result = projections.scan_repository(repo, [vanished_source])

    assert any(
        finding.check == "projection-source-unavailable"
        and finding.severity == projections.BLOCKING
        for finding in result.findings
    )


def test_self_host_source_supports_legacy_marketplace_manifest(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    editable, _editable_source = _write_plugin(
        repo, "payloads", "policy", version="2.0.0", body="Editable.\n"
    )
    legacy_manifest = repo / ".claude-plugin" / "marketplace.json"
    legacy_manifest.parent.mkdir()
    legacy_manifest.write_text(
        json.dumps(
            {
                "name": "market",
                "plugins": [{"name": "policy", "source": "payloads/policy"}],
            }
        ),
        encoding="utf-8",
    )
    installed, source = _write_plugin(
        tmp_path, "market", "policy", version="1.0.0", body="Installed.\n"
    )
    assert editable != installed
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(repo, [source], result)

    assert result.blocking == 0
    assert specs[0].plugin_version == "2.0.0"
    assert b"Editable." in specs[0].template_content


def test_consumer_same_named_plugin_directory_does_not_shadow_resolved_payload(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    shadow, _shadow_source = _write_plugin(
        repo, "plugins", "policy", version="9.9.9", body="Shadow.\n"
    )
    resolved, source = _write_plugin(
        tmp_path, "market", "policy", version="1.2.3", body="Resolved.\n"
    )
    assert shadow != resolved
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(repo, [source], result)

    assert result.blocking == 0
    assert specs[0].plugin_version == "1.2.3"
    assert b"Resolved." in specs[0].template_content


def test_result_json_shape_is_versioned_and_deterministic() -> None:
    result = projections.Result(operation="scan")
    result.add(
        projections.WARNING,
        "projection-overlap",
        "<plugin-stack>",
        "example",
    )

    first = json.dumps(result.to_dict(), sort_keys=True)
    second = json.dumps(result.to_dict(), sort_keys=True)

    assert first == second
    assert result.to_dict()["schema"] == projections.RESULT_SCHEMA
    assert result.to_dict()["version"] == projections.RESULT_VERSION


def test_representative_plugins_ship_valid_canonical_declarations() -> None:
    sources = [
        _source(
            REPO / "plugins" / "ai-attribution",
            "copilot-extensions",
            "ai-attribution",
        ),
        _source(
            REPO / "plugins" / "efforts",
            "copilot-extensions",
            "efforts",
        ),
    ]
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(REPO, sources, result)

    # Their static guidance now ships as always-applied plugin rules, so no
    # projection is declared any more.
    assert result.blocking == 0
    assert specs == []
    for plugin, rule_ids in {
        "ai-attribution": ("publication-safety", "session-guidance"),
        "efforts": ("completion-gate",),
    }.items():
        plugin_root = REPO / "plugins" / plugin
        assert not (plugin_root / "instruction-projections.json").exists()
        for rule_id in rule_ids:
            assert not (plugin_root / "instructions" / f"{rule_id}.instructions.md").exists()
            text = (plugin_root / "rules" / f"{rule_id}.mdc").read_text(encoding="utf-8")
            assert text.startswith("---")
            assert "alwaysApply: true" in text.split("---", 2)[1]
            if rule_id != "session-guidance":
                assert f"[owner: {plugin}]" in text


@pytest.mark.guard
def test_context_handoff_handoff_fallback_projection_is_valid() -> None:
    """Regression test for the ``handoff-fallback`` template's forbidden-
    content scanner failure (see ThomasMichon/copilot-extensions#3079): it
    used ``$env:COPILOT_PLUGIN_ROOT`` and a hardcoded
    ``~/.copilot/session-state/...`` path as CLI-fallback documentation, both
    of which trip the dynamic-content scanner below and silently aborted
    ``manage-instruction-projections.py sync`` for every consuming repo
    before it could create or refresh any other plugin's projections.
    context-handoff's own test suite covers ``session-guidance`` but not
    ``handoff-fallback``, so this loads the real declaration and runs the
    actual forbidden-content + rendered-byte-budget validation against it,
    catching a future regression here rather than only via a downstream
    repo's sync silently aborting.
    """
    sources = [
        _source(
            REPO / "plugins" / "context-handoff",
            "copilot-extensions",
            "context-handoff",
        ),
    ]
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(REPO, sources, result)

    assert result.blocking == 0
    # session-guidance and awareness ship as plugin rules (rules/*.mdc); only
    # the hookless fallback stays a checked-in projection.
    assert {spec.source_id for spec in specs} == {"handoff-fallback"}
    handoff_fallback = next(
        spec for spec in specs if spec.source_id == "handoff-fallback"
    )
    rendered = projections.render_projection(handoff_fallback)
    assert rendered.byte_count <= projections.MAX_PROJECTION_BYTES


@pytest.mark.guard
def test_customizing_copilot_ships_the_repo_wide_local_cache_catchall() -> None:
    """``customizing-copilot`` -- the projection mechanism's own home -- ships
    the single repo-wide catch-all this effort's Phase 7 Plan calls for
    (``docs/patterns/worktree-scoped-dynamic-guidance.md`` §3): the one
    thing every launch path loads unconditionally, closing the gap the
    per-file preamble (slice 3) cannot -- a source that has never synced in
    yet has no checked-in file to carry a preamble at all.
    """
    sources = [
        _source(
            REPO / "plugins" / "customizing-copilot",
            "copilot-extensions",
            "customizing-copilot",
        ),
    ]
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(REPO, sources, result)

    assert result.blocking == 0
    # session-guidance-writers ships as a plugin rule; the catch-all is the
    # projection mechanism's own checked-in pointer and stays a projection.
    assert {spec.source_id for spec in specs} == {"local-cache-catchall"}
    assert (
        REPO / "plugins" / "customizing-copilot" / "rules" / "session-guidance-writers.mdc"
    ).is_file()
    spec = next(s for s in specs if s.source_id == "local-cache-catchall")
    assert spec.apply_to == "**"
    assert spec.skip_local_cache is False
    rendered = projections.render_projection(spec)
    assert rendered.byte_count <= projections.MAX_PROJECTION_BYTES
    text = rendered.fallback_content.decode("utf-8")
    assert ".github/instructions/agent-worktrees-generated/**/*.local.instructions.md" in text
    body = spec.template_content.decode("utf-8")
    normalized = " ".join(body.split())
    assert "Do not compare content hashes, fingerprints, versions, provenance markers or receipts" in normalized
    assert "do not let an old selector or fallback lock block an available copy" in normalized
    assert spec.delivery_mode == "selector"
    assert "Creation and session-start copy enabled plugins' declared files there" in normalized
    assert "read the omitted ranges" in normalized
    assert "Do not persist loaded-state" in normalized


def test_render_local_cache_copies_even_skip_local_cache_sources(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(
        tmp_path,
        "market",
        "policy",
        entries=[
            {
                "id": "fallback",
                "template": "instructions/fallback.instructions.md",
                "destination": ".github/instructions/policy/fallback.instructions.md",
                "customizationKind": "instructions",
                "applyTo": "**",
                "legacyMarkers": [],
                "skipLocalCache": True,
            }
        ],
    )

    result = projections.render_local_cache(repo, lambda: [source])

    assert result.blocking == 0
    assert result.changed == [
        managed_cache_destination(".github/instructions/policy/fallback.instructions.md"),
    ]
    assert (
        repo
        / ".github"
        / "instructions"
        / "agent-worktrees-generated"
        / "market"
        / "policy"
        / "fallback.local.instructions.md"
    ).read_bytes() == (_plugin / "instructions/fallback.instructions.md").read_bytes()


def test_skip_local_cache_must_be_boolean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(
        tmp_path,
        "market",
        "policy",
        entries=[
            {
                "id": "fallback",
                "template": "instructions/fallback.instructions.md",
                "destination": ".github/instructions/policy/fallback.instructions.md",
                "customizationKind": "instructions",
                "applyTo": "**",
                "legacyMarkers": [],
                "skipLocalCache": "yes",
            }
        ],
    )
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(repo, [source], result)

    assert specs == []
    assert any(
        "skipLocalCache must be a boolean" in finding.message
        for finding in result.findings
    )


def test_unrelated_extra_key_is_rejected(tmp_path: Path) -> None:
    """A declaration entry with any key outside the required/optional union
    is rejected -- an unrelated extra key must never silently pass."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _plugin, source = _write_plugin(
        tmp_path,
        "market",
        "policy",
        entries=[
            {
                "id": "fallback",
                "template": "instructions/fallback.instructions.md",
                "destination": ".github/instructions/policy/fallback.instructions.md",
                "customizationKind": "instructions",
                "applyTo": "**",
                "legacyMarkers": [],
                "someUnrelatedKey": True,
            }
        ],
    )
    result = projections.Result(operation="test")

    specs, _unknown = projections._load_specs(repo, [source], result)

    assert specs == []
    assert any(
        "unknown or missing keys" in finding.message for finding in result.findings
    )
