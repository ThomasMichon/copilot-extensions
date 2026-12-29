"""Target-only author discovery does not need or provide claimant custody."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_worktrees import __main__ as cli, config, invocation_project, related, repos
from agent_worktrees.invocation_project import resolve_invocation_project
from agent_worktrees.project_routing import _is_no_project_invocation

_TARGET = "owner/widget"
_REMOTE = "https://forge.example/owner/widget.git"
_ARGS = ["pr-author-capabilities", f"--repo={_TARGET}", "--json"]


def test_projectless_capabilities_load_only_the_exact_registered_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import pr_capability_policy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit: (None, None))
    policy = config.PRConfig(enabled=True, provider="gitea", repository=_TARGET)
    loaded: list[str] = []

    def registered(*, strict: bool) -> list[repos.RepoEntry]:
        assert strict
        return [
            repos.RepoEntry(name="unrelated", remote="https://forge.example/owner/other.git"),
            repos.RepoEntry(name="local-widget", remote=_REMOTE),
        ]

    def load(entry: repos.RepoEntry) -> config.PRConfig:
        loaded.append(entry.name)
        return policy

    monkeypatch.setattr(repos, "list_repos", registered)
    monkeypatch.setattr(pr_capability_policy, "acquire", load)
    assert cli.main(_ARGS) == 0
    payload = json.loads(capfd.readouterr().out)
    assert payload["repo"] == _TARGET and payload["provider"] == "gitea"
    assert payload["operations"]["qualified-create"] is True
    assert payload["operations"]["thread-resolve"] is False
    assert loaded == ["local-widget"] and config.active_project() is None
    assert not _is_no_project_invocation(["pr-update", f"--repo={_TARGET}", "--json"])


@pytest.mark.parametrize("count,detail", [
    (0, "needs a registered PR target"),
    (2, "Ambiguous registered PR target"),
])
def test_projectless_capabilities_refuse_missing_or_ambiguous_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capfd: pytest.CaptureFixture[str],
    count: int, detail: str,
) -> None:
    from agent_worktrees import pr_capability_policy

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit: (None, None))
    monkeypatch.setattr(repos, "list_repos", lambda *, strict: [
        repos.RepoEntry(name=f"widget-{i}", remote=_REMOTE) for i in range(count)
    ])
    monkeypatch.setattr(pr_capability_policy, "acquire", lambda _entry: pytest.fail("ambiguous policy loaded"))
    assert cli.main(_ARGS) == 1
    payload = json.loads(capfd.readouterr().out)
    assert payload["repo"] == _TARGET and detail in payload["error"]
    assert "operations" not in payload


@pytest.fixture
def layered_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Path, Path]:
    from dropin_registry import ScanAuthority
    from plugin_activation import ActivationReport

    anchor = tmp_path / "anchor"
    anchor.mkdir()
    repo_config = config.inrepo_config_path(anchor)
    repo_config.parent.mkdir(parents=True)
    repo_config.write_text("pr: {enabled: true, provider: gitea, repository: owner/widget}\n", "utf-8")
    state = tmp_path / "state"
    (state / "widget").mkdir(parents=True)
    control = tmp_path / "control"
    control.mkdir()
    (control / "machines.yaml").write_text("control_plane: {project: control}\n", "utf-8")
    registry = tmp_path / "repos.yaml"
    registry.write_text(json.dumps({"repos": {
        "control": {"remote": "https://forge.example/owner/control.git", "class": "worktree",
                    **dict.fromkeys(("wsl", "linux", "windows"), str(control))},
        "widget": {"remote": _REMOTE, "class": "worktree",
                   **dict.fromkeys(("wsl", "linux", "windows"), str(anchor))},
    }}), "utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(cli, "_resolve_active_project", lambda _explicit: (None, None))
    monkeypatch.setattr(config, "project_dir", lambda name=None: state / (name or config.project_name()))
    monkeypatch.setattr(config, "global_config_path", lambda: tmp_path / "global.yaml")
    monkeypatch.setattr(repos, "_repos_yaml_path", lambda: registry)
    monkeypatch.delenv(related.INSTALLED_PLUGINS_ENV, raising=False)
    monkeypatch.setattr(related, "resolve_active_plugins", lambda **_: ActivationReport(ScanAuthority.ABSENT, {}))
    overlay = related.legacy_related_path(control)
    overlay.parent.mkdir(parents=True)
    return state / "widget" / "config.yaml", overlay


@pytest.mark.parametrize("override", [
    "repos: [\n", "repos: []\n", "repos: {widget: false}\n",
    "repos: {widget: {pr: {enabled: 'false'}}}\n",
])
def test_projectless_capabilities_do_not_advertise_fallthrough_from_broken_override(
    layered_policy: tuple[Path, Path], capfd: pytest.CaptureFixture[str], override: str,
) -> None:
    machine, _ = layered_policy
    assert cli.main(_ARGS) == 0
    assert json.loads(capfd.readouterr().out)["operations"]["qualified-create"] is True

    machine.write_text(override, "utf-8")
    assert cli.main(_ARGS) == 0
    refused = json.loads(capfd.readouterr().out)
    assert refused["policy_evidence"] == "incomplete"
    assert refused["provider"] is None and not any(refused["operations"].values())


def test_projectless_capabilities_keep_the_effective_control_plane_policy(
    layered_policy: tuple[Path, Path], capfd: pytest.CaptureFixture[str],
) -> None:
    machine, overlay = layered_policy
    overlay.write_text(
        "related: {widget: {pr: {enabled: false, provider: github, repository: owner/widget}}}\n",
        "utf-8",
    )
    assert cli.main(_ARGS) == 0
    controlled = json.loads(capfd.readouterr().out)
    assert controlled["provider"] == "github"
    assert controlled["operations"]["qualified-create"] is False
    assert "policy_evidence" not in controlled

    machine.write_text("repos: {widget: {pr: {enabled: true}}}\n", "utf-8")
    assert cli.main(_ARGS) == 0
    local = json.loads(capfd.readouterr().out)
    assert local["provider"] == "github" and local["operations"]["qualified-create"] is True

    overlay.write_text("related: [\n", "utf-8")
    assert cli.main(_ARGS) == 0
    refused = json.loads(capfd.readouterr().out)
    assert refused["policy_evidence"] == "incomplete" and not any(refused["operations"].values())


@pytest.mark.parametrize("duplicate", [
    "related:\n  widget: {pr: {enabled: false}}\n  widget: {summary: Example}\n",
    "related:\n  widget:\n    pr: {enabled: false, enabled: true}\n",
])
def test_projectless_capabilities_refuse_duplicate_related_policy(
    layered_policy: tuple[Path, Path], capfd: pytest.CaptureFixture[str], duplicate: str,
) -> None:
    _, overlay = layered_policy
    overlay.write_text(duplicate, "utf-8")
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


def test_projectless_capabilities_refuse_duplicate_control_plane_binding(
    layered_policy: tuple[Path, Path], tmp_path: Path, capfd: pytest.CaptureFixture[str],
) -> None:
    _, overlay = layered_policy
    overlay.write_text("related: {widget: {pr: {enabled: false, provider: github}}}\n", "utf-8")
    machines = tmp_path / "control" / "machines.yaml"

    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["provider"] == "github" and result["operations"]["qualified-create"] is False

    machines.write_text(machines.read_text("utf-8") + "control_plane: null\n", "utf-8")
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


@pytest.fixture
def active_contribution(
    layered_policy: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Path:
    from dropin_registry import EntryDecision, ScanAuthority
    from plugin_activation import ActivationReport, ActivePlugin

    root = tmp_path / "plugin"
    contribution = related.legacy_related_path(root)
    contribution.parent.mkdir(parents=True)
    (root / "plugin.json").write_text('{"name": "example"}', "utf-8")
    contribution.write_text("related: {widget: {pr: {enabled: false, provider: github}}}\n", "utf-8")
    active = ActivePlugin("example@sample", "example", "sample", root, ("global",))
    activation = ActivationReport(ScanAuthority.COMPLETE, {active.source: EntryDecision.active(active)})
    monkeypatch.setattr(related, "resolve_active_plugins", lambda **_: activation)
    return contribution


@pytest.mark.parametrize("failure", ["stat", "read"])
def test_projectless_capabilities_refuse_lost_active_contribution(
    active_contribution: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], failure: str,
) -> None:
    from test_related import _deny_source_stat_with_loop

    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["provider"] == "github" and result["operations"]["qualified-create"] is False

    if failure == "stat":
        _deny_source_stat_with_loop(monkeypatch, active_contribution)
    else:
        original_read = Path.read_text

        def vanished(path: Path, *args: str, **kwargs: str) -> str:
            if path == active_contribution:
                raise FileNotFoundError(path)
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", vanished)
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


@pytest.mark.parametrize("policy", ["enabled: 'false'", "provider: invalid", "repository: invalid-slug"])
def test_projectless_capabilities_refuse_malformed_policy_hidden_by_a_later_graft(
    layered_policy: tuple[Path, Path], active_contribution: Path,
    capfd: pytest.CaptureFixture[str], policy: str,
) -> None:
    _, overlay = layered_policy
    active_contribution.write_text(f"related: {{widget: {{pr: {{{policy}}}}}}}\n", "utf-8")
    overlay.write_text("related: {widget: {pr: {provider: github}}}\n", "utf-8")

    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


@pytest.mark.parametrize("source", ["machine", "related"])
def test_projectless_capabilities_preserve_explicit_checkout_free_binding(
    layered_policy: tuple[Path, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str], source: str,
) -> None:
    machine, overlay = layered_policy
    registry = tmp_path / "repos.yaml"
    records = json.loads(registry.read_text("utf-8"))
    for platform in ("wsl", "linux", "windows"):
        del records["repos"]["widget"][platform]
    registry.write_text(json.dumps(records), "utf-8")
    binding = "widget: {pr: {enabled: true, provider: github, repository: owner/widget}}\n"
    if source == "machine":
        machine.write_text("repos:\n  " + binding, "utf-8")
    else:
        overlay.write_text("related:\n  " + binding, "utf-8")

    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["provider"] == "github" and result["operations"]["qualified-create"] is True
    assert "policy_evidence" not in result

    with monkeypatch.context() as patch:
        patch.setattr(cli, "_resolve_active_project", invocation_project._resolve_active_project)
        patch.setattr(config, "_ACTIVE_PROJECT", None)
        assert cli.main(["--project", "widget", *_ARGS]) == 0
        result = json.loads(capfd.readouterr().out)
        assert result["provider"] == "github" and result["operations"]["qualified-create"] is True

    machine.write_text(
        json.dumps({"repos": {"widget": {
            "anchor": str(tmp_path / "missing-checkout"),
            "pr": {"enabled": True, "provider": "github", "repository": _TARGET},
        }}}), "utf-8",
    )
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


def test_projectless_capabilities_accept_absent_optional_marketplace_config(
    layered_policy: tuple[Path, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import registry_paths
    from test_registry_paths import _payload, _select, _stamp

    _, overlay = layered_policy
    payload = _payload(tmp_path, "packaged-worktrees")
    receipt, _ = _stamp(
        tmp_path / "durable", payload, marketplace="example", repository="owner/extensions",
    )
    _select(monkeypatch, receipt, payload)
    context = registry_paths.installation_context()
    assert context is not None and context["marketplaceId"]
    config.global_config_path().write_text("machine: local-fixture\n", "utf-8")
    (tmp_path / "control" / "machines.yaml").write_text(
        "control_plane: {project: control}\nmachines: {}\n", "utf-8",
    )
    overlay.write_text("related: {widget: {pr: {enabled: true, provider: github}}}\n", "utf-8")
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["provider"] == "github"
    assert result["operations"]["qualified-create"] is True
    assert "policy_evidence" not in result

    marketplace_overlay = (
        tmp_path / "control" / config.MARKETPLACE_OVERLAYS_DIR
        / context["marketplaceId"] / "config.yaml"
    )
    marketplace_overlay.parent.mkdir(parents=True)
    marketplace_overlay.write_text("invalid: [\n", "utf-8")
    assert cli.main(_ARGS) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["policy_evidence"] == "incomplete" and not any(result["operations"].values())


def test_projectless_capabilities_never_acquire_an_unrelated_siblings_policy(
    layered_policy: tuple[Path, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    machine, overlay = layered_policy
    sibling = tmp_path / "sibling"
    broken_policy = config.inrepo_config_path(sibling)
    broken_policy.parent.mkdir(parents=True)
    broken_policy.write_text("pr: [\n", "utf-8")
    unrelated = json.dumps({"repos": {"sibling": {"anchor": str(sibling)}}})
    machine.write_text(unrelated, "utf-8")
    control_state = config.project_dir("control")
    control_state.mkdir()
    (control_state / "config.yaml").write_text(unrelated, "utf-8")
    overlay.write_text("related: {widget: {pr: {enabled: true, provider: github}}}\n", "utf-8")
    load = config._load_inrepo_config
    acquired: list[Path] = []

    def observe(anchor: str, *, strict: bool = False) -> dict[str, object]:
        acquired.append(Path(anchor))
        return load(anchor, strict=strict)

    monkeypatch.setattr(config, "_load_inrepo_config", observe)
    assert cli.main(_ARGS) == 0
    response = json.loads(capfd.readouterr().out)
    assert response["provider"] == "github" and response["operations"]["qualified-create"] is True
    assert "policy_evidence" not in response and sibling not in acquired


def test_explicit_unavailable_project_cannot_fall_back_to_target_only_discovery() -> None:
    with pytest.raises(ValueError, match="Explicit project is unavailable"):
        resolve_invocation_project(
            _ARGS, "unavailable", lambda _: (None, None), lambda _: False, _is_no_project_invocation,
        )


@pytest.mark.parametrize("use_config", [False, True])
def test_explicit_unavailable_project_cannot_borrow_a_legacy_other_repository(
    layered_policy: tuple[Path, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str], use_config: bool,
) -> None:
    monkeypatch.setattr(cli, "_resolve_active_project", invocation_project._resolve_active_project)
    legacy = config.project_dir("unavailable")
    legacy.mkdir()
    policy = legacy / "config.yaml"
    policy.write_text(json.dumps({"repos": {"widget": {
        "anchor": str(tmp_path / "anchor"),
        "pr": {"enabled": True, "provider": "github", "repository": _TARGET},
    }}}), "utf-8")

    args = [*_ARGS, "--config", str(policy)] if use_config else _ARGS
    assert cli.main(["--project", "unavailable", *args]) != 0
    output = capfd.readouterr()
    assert "Explicit project is unavailable" in output.out + output.err


def test_explicit_project_config_can_supply_its_own_checkout_free_binding(
    layered_policy: tuple[Path, Path], tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_resolve_active_project", invocation_project._resolve_active_project)
    policy = tmp_path / "policy.yaml"
    binding: dict[str, dict[str, object]] = {
        "standalone": {"pr": {"enabled": True, "provider": "github", "repository": _TARGET}},
    }
    policy.write_text(json.dumps({"repos": binding}), "utf-8")

    args = ["--project", "standalone", *_ARGS, "--config", str(policy)]
    assert cli.main(args) == 0
    result = json.loads(capfd.readouterr().out)
    assert result["provider"] == "github" and result["operations"]["qualified-create"] is True

    binding["standalone"]["anchor"] = str(tmp_path / "missing-checkout")
    policy.write_text(json.dumps({"repos": binding}), "utf-8")
    assert cli.main(args) == 1
    result = json.loads(capfd.readouterr().out)
    assert "Explicit project is unavailable" in result["error"] and "operations" not in result
