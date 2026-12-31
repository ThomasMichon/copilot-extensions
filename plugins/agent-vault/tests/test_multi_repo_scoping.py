"""Tests for footprint registry preference, multi-repo scoping, and repository-independent resolution."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from configuration_context import RepositoryContextRequired
from configuration_layers import ConfigurationError

from agent_vault import (
    cli,
    config,
    configuration,
    configuration_scope,
    invocation,
    multi_repo,
    repo_discovery,
)


def _write_registry(
    reg_dir: Path,
    repos: dict[str, dict[str, str]],
    *,
    projects: list[str] | None = None,
) -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    lines = ["repos:"]
    for name, entry in repos.items():
        lines.append(f"  {name}:")
        for key, value in entry.items():
            lines.append(f"    {key}: {json.dumps(value)}")
    (reg_dir / "repos.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if projects is not None:
        proj_lines = ["projects:", *[f"  {name}: {{}}" for name in projects]]
        (reg_dir / "projects.yaml").write_text("\n".join(proj_lines) + "\n", encoding="utf-8")


@pytest.fixture
def multi_repo_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    home = tmp_path / "home"
    neutral = tmp_path / "neutral"
    repo_a = tmp_path / "repos" / "repo-a"
    repo_b = tmp_path / "repos" / "repo-b"
    repo_c = tmp_path / "repos" / "repo-c"
    for directory in (home, neutral, repo_a, repo_b, repo_c):
        directory.mkdir(parents=True)

    (repo_a / "a-manifest.txt").write_text("service/a-token | password\n", encoding="utf-8")
    (repo_a / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "GroupA",
                "cache_entries": ["a/direct"],
                "cache_manifests": ["a-manifest.txt"],
            }
        ),
        encoding="utf-8",
    )
    (repo_b / "b-manifest.txt").write_text("service/b-token | password\n", encoding="utf-8")
    (repo_b / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "GroupB",
                "cache_entries": ["a/direct", "b/only"],
                "cache_manifests": ["b-manifest.txt"],
            }
        ),
        encoding="utf-8",
    )
    (repo_c / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "beta",
                "group": "GroupC",
                "cache_entries": ["c/beta-key"],
            }
        ),
        encoding="utf-8",
    )

    native = home / "agent-vault-config.json"
    native.write_text(
        json.dumps(
            {
                "vaults": {
                    "alpha": {"kpdb": str(tmp_path / "alpha.kdbx")},
                    "beta": {"kpdb": str(tmp_path / "beta.kdbx")},
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_VAULT_CONFIG", str(native))
    for key in (
        "AGENT_VAULT",
        "KPDB",
        "VAULT_GROUP",
        "AGENT_VAULT_PORT",
        "AGENT_VAULT_PINNED_CONTEXT",
        "AGENT_CONFIGURATION_CONTEXT",
        "COPILOT_EXTENSIONS_CONTEXT",
        "COPILOT_EXTENSIONS_HOME",
        "AGENT_RT_ROOT",
        "AGENT_HOME",
        "AGENT_WORKTREES_HOME",
        "AGENT_VAULT_HOME",
        "AGENT_VAULT_NO_REPO_DISCOVERY",
        "AGENT_VAULT_REPO_INDEPENDENT",
        "_AGENT_VAULT_FIRST_USE_ROOT",
        "COPILOT_PLUGIN_INSTALL_STAGED",
        "COPILOT_EXTENSIONS_INSTALL_PROJECT_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(config, "_ext_config", lambda _cwd: {})
    monkeypatch.setattr(configuration, "_legacy_report", lambda *_args: None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_CONFIGURATION_ROOT", None)
    monkeypatch.setattr(configuration_scope, "_SERVICE_NATIVE_DEFAULT", False)

    plat = repo_discovery.detect_platform()
    _write_registry(
        home / ".copilot-extensions" / "registry",
        {
            "repo-a": {"class": "worktree", plat: str(repo_a)},
            "repo-b": {"class": "worktree", plat: str(repo_b)},
            "repo-c": {"class": "worktree", plat: str(repo_c)},
        },
        projects=["repo-a", "repo-b", "repo-c"],
    )
    monkeypatch.chdir(neutral)
    return SimpleNamespace(
        home=home,
        neutral=neutral,
        native=native,
        repo_a=repo_a,
        repo_b=repo_b,
        repo_c=repo_c,
        plat=plat,
    )


def test_footprint_registry_preferred_over_legacy_registry(
    multi_repo_env: SimpleNamespace, tmp_path: Path
) -> None:
    stale_repo = tmp_path / "repos" / "legacy-only"
    stale_repo.mkdir(parents=True)
    (stale_repo / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta"}), encoding="utf-8",
    )
    _write_registry(
        multi_repo_env.home / ".agent-worktrees",
        {"legacy-only": {"class": "worktree", multi_repo_env.plat: str(stale_repo)}},
        projects=["legacy-only"],
    )

    enabled = repo_discovery.discover_enabled_repos()
    assert [repo.name for repo in enabled] == ["repo-a", "repo-b", "repo-c"]

    # Removing the new-footprint registry falls back cleanly to ~/.agent-worktrees.
    (multi_repo_env.home / ".copilot-extensions" / "registry" / "repos.yaml").unlink()
    fallback = repo_discovery.discover_enabled_repos()
    assert [repo.name for repo in fallback] == ["legacy-only"]


def test_resolve_project_repo_and_fail_closed_on_unknown(multi_repo_env: SimpleNamespace) -> None:
    resolved = repo_discovery.resolve_project_repo("REPO-B")
    assert resolved.name == "repo-b"
    assert resolved.path == multi_repo_env.repo_b.resolve()

    with pytest.raises(ConfigurationError, match="unknown or unconfigured project"):
        repo_discovery.resolve_project_repo("does-not-exist")


def test_aggregate_sweep_batches_by_vault_and_resolves_relative_manifests(
    multi_repo_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    args = SimpleNamespace(entry=[], manifest=None, machine=None)
    targets = multi_repo.resolve_aggregate_targets(args)
    assert [t.project for t in targets] == ["repo-a", "repo-b", "repo-c"]

    batches = multi_repo.group_targets_by_vault(targets)
    assert len(batches) == 2
    assert batches[0].vault_name == "alpha"
    assert batches[0].projects == ("repo-a", "repo-b")
    # Distinct groups on a shared vault are root-qualified so entries never collide.
    assert batches[0].entries == (
        ("/a/direct", "password"),
        ("/service/a-token", "password"),
        ("/b/only", "password"),
        ("/service/b-token", "password"),
    )
    assert batches[1].vault_name == "beta"
    assert batches[1].projects == ("repo-c",)
    assert batches[1].entries == (("c/beta-key", "password"),)

    # Inside repo-a, default scope narrows to repo-a; --all-projects overrides back to all 3.
    monkeypatch.chdir(multi_repo_env.repo_a)
    narrow = multi_repo.resolve_aggregate_targets(args)
    assert len(narrow) == 1
    assert narrow[0].root == multi_repo_env.repo_a.resolve()

    with invocation.use_invocation_scope(all_projects=True):
        wide = multi_repo.resolve_aggregate_targets(args)
    assert [t.project for t in wide] == ["repo-a", "repo-b", "repo-c"]


def test_explicit_project_and_vault_override_conflicting_cwd(
    multi_repo_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(multi_repo_env.repo_a)

    # Explicit --project repo-c launched from inside repo-a resolves repo-c (beta / GroupC).
    assert cli.main(["--project", "repo-c", "which", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["vault_name"] == "beta"
    assert payload["group"] == "GroupC"

    # Explicit --vault beta launched from inside repo-a bypasses repo-a's alpha/GroupA.
    with invocation.use_invocation_scope(vault="beta"):
        ctx = config.resolve_context(strict=True)
    assert ctx.vault_name == "beta"
    assert ctx.sources["vault"] == "cli"
    assert ctx.group is None

    # Single-entry commands reject --all-projects and multiple --project flags fail-closed.
    assert cli.main(["--all-projects", "get", "a/direct"]) == 2
    assert cli.main(["--project", "repo-a", "--project", "repo-b", "get", "a/direct"]) == 2


def test_repository_independent_uses_default_vault_and_fails_closed_when_ambiguous(
    multi_repo_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Launched inside repo-a (which specifies alpha), repo-independent mode must NOT
    # inherit repo-a; with no default_vault and 3 competing repos it fails closed.
    monkeypatch.chdir(multi_repo_env.repo_a)
    monkeypatch.setenv("AGENT_VAULT_REPO_INDEPENDENT", "1")
    with pytest.raises(RepositoryContextRequired):
        config.resolve_context(strict=True)

    # Once machine default_vault=beta is configured, repo-independent mode resolves
    # directly to beta even when launched inside repo-a (alpha).
    multi_repo_env.native.write_text(
        json.dumps(
            {
                "default_vault": "beta",
                "vaults": {
                    "alpha": {"kpdb": str(multi_repo_env.home / "alpha.kdbx")},
                    "beta": {"kpdb": str(multi_repo_env.home / "beta.kdbx")},
                },
            }
        ),
        encoding="utf-8",
    )
    ctx = config.resolve_context(strict=True)
    assert ctx.vault_name == "beta"
    assert ctx.sources["vault"] == "global"
    assert ctx.group is None

    # ReadSession.activate() (used by has/list/search/show and MutationSession add/remove)
    # must NOT bind ambient repo-a CWD as configuration_root when repo-independent or --vault is set.
    from agent_vault.read_client import ReadSession

    session = ReadSession()
    with session.activate():
        assert session.context is not None
        assert session.context.vault_name == "beta"
        assert session.context.group is None
        assert invocation.configuration_root() is None


def test_review_regressions_non_strict_unknown_vault_group_ownership_colons_rootless_and_json_envelope(
    multi_repo_env: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Unknown explicit --vault fails closed even for non-strict resolve_context() callers.
    with invocation.use_invocation_scope(vault="alhpa"):
        with pytest.raises(RuntimeError, match="unknown vault"):
            config.resolve_context(strict=False)

    # 2. invocation_contract advertises repository-scope-selectors-v1.
    assert "repository-scope-selectors-v1" in invocation.invocation_contract()["capabilities"]

    # 3. Bare entry names in distinct groups on a shared vault remain distinct, and
    #    colon-containing entry names from a non-primary repo pass through intact.
    (multi_repo_env.repo_a / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "group": "GroupA", "cache_entries": ["token"]}),
        encoding="utf-8",
    )
    (multi_repo_env.repo_b / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "GroupB",
                "cache_entries": ["token", "service:prod"],
            }
        ),
        encoding="utf-8",
    )
    # Unrelated beta repo has an unreadable manifest -- --vault alpha must skip it before plan load.
    (multi_repo_env.repo_c / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta", "cache_manifests": ["missing-manifest.txt"]}),
        encoding="utf-8",
    )
    args = SimpleNamespace(entry=[], manifest=None, machine=None, json=True)
    with invocation.use_invocation_scope(vault="alpha"):
        targets = multi_repo.resolve_aggregate_targets(args)
    batches = multi_repo.group_targets_by_vault(targets)
    assert len(batches) == 1
    assert batches[0].entries == (
        ("/GroupA/token", "password"),
        ("/GroupB/token", "password"),
        ("/GroupB/service:prod", "password"),
    )

    # 4. Mixed local vs selected-service maintenance owners never collapse into one batch.
    (multi_repo_env.repo_b / ".agent-vault.json").write_text(
        json.dumps(
            {
                "enabled": True,
                "vault": "alpha",
                "group": "GroupB",
                "cache_entries": ["service:prod"],
                "cache_maintenance": "selected-service",
            }
        ),
        encoding="utf-8",
    )
    with invocation.use_invocation_scope(vault="alpha"):
        mixed_targets = multi_repo.resolve_aggregate_targets(args)
    mixed_batches = multi_repo.group_targets_by_vault(mixed_targets)
    assert len(mixed_batches) == 2
    assert {b.service_owned for b in mixed_batches} == {False, True}

    # 5. Multi-batch JSON emits one parseable attributed JSON envelope, and preplanned
    #    structured entries keep colons uncorrupted.
    seen_plans: list[list[tuple[str, str]]] = []

    def fake_runner(batch_args: SimpleNamespace) -> int:
        from agent_vault.cache_targets import command_plan

        plan = command_plan(batch_args)
        assert plan is not None
        seen_plans.append(list(plan.entries))
        print(json.dumps({"count": len(plan.entries), "service_owned": plan.service_owned}))
        return 0

    with invocation.use_invocation_scope(vault="alpha"):
        assert multi_repo.run_scoped_aggregate(args, fake_runner, include_entries=True) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert len(envelope["batches"]) == 2
    assert any(entries == [("service:prod", "password")] for entries in seen_plans)

    # 6. Rootless --vault selection never recurses in run_scoped_aggregate.
    multi_repo_env.native.write_text(
        json.dumps(
            {
                "vaults": {
                    "alpha": {"kpdb": str(multi_repo_env.home / "alpha.kdbx")},
                    "beta": {"kpdb": str(multi_repo_env.home / "beta.kdbx")},
                    "gamma": {"kpdb": str(multi_repo_env.home / "gamma.kdbx")},
                }
            }
        ),
        encoding="utf-8",
    )
    calls: list[str] = []

    def rootless_runner(batch_args: SimpleNamespace) -> int:
        if multi_repo.should_use_multi_repo_dispatch():
            return multi_repo.run_scoped_aggregate(batch_args, rootless_runner, include_entries=False)
        calls.append(config.resolve_context().vault_name or "")
        return 0

    with invocation.use_invocation_scope(vault="gamma"):
        assert rootless_runner(SimpleNamespace(json=False)) == 0
    assert calls == ["gamma"]

    # 7. Rootless --vault gamma launched from inside repo-a does NOT import repo-a's cache entries.
    monkeypatch.chdir(multi_repo_env.repo_a)
    with invocation.use_invocation_scope(vault="gamma"):
        gamma_targets = multi_repo.resolve_aggregate_targets(args, include_entries=True)
    assert len(gamma_targets) == 1
    assert gamma_targets[0].context.vault_name == "gamma"
    assert gamma_targets[0].entries == ()

    # 8. Noun-verb alias 'cache status' is recognized as an aggregate command.
    assert invocation._leading_command(["cache", "status", "--json"]) == "cache-status"

    # 9. Ungrouped repo entry stays '/token' even when launched from GroupA's checkout.
    assert multi_repo._qualify_entry_for_batch("token", None) == "/token"

    # 10. Local-cache multi-vault sweep with colliding normalized entry fails closed.
    (multi_repo_env.repo_a / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "alpha", "cache_entries": ["shared/secret"]}),
        encoding="utf-8",
    )
    (multi_repo_env.repo_c / ".agent-vault.json").write_text(
        json.dumps({"enabled": True, "vault": "beta", "cache_entries": ["shared/secret"]}),
        encoding="utf-8",
    )
    with invocation.use_invocation_scope(projects=("repo-a", "repo-c")):
        assert multi_repo.run_scoped_aggregate(
            SimpleNamespace(entry=[], manifest=None, machine=None, json=False),
            lambda _a: 0,
            include_entries=True,
        ) == 2
