from pathlib import Path
from unittest.mock import patch

import pytest

from worktree_manager import bootstrap_harness as boot
from worktree_manager import registered_suite, runtime_source_repository, source_config
from worktree_manager.harness_onboarding import target_machines


def test_refresh_accepts_only_untracked_generated_overlay(tmp_path: Path) -> None:
    boot._git(tmp_path, "init", "--quiet")
    output = tmp_path / ".github/copilot/settings.local.json"
    output.parent.mkdir(parents=True)
    output.write_text("{}", encoding="utf-8")
    assert not boot._refresh_clean(tmp_path)
    output.write_text('{"_agentWorktreesKnowledgePluginOverlay":{"version":1,"marketplaces":{},'
                      '"enabledPlugins":{}}}', encoding="utf-8")
    assert boot._refresh_clean(tmp_path)
    other = tmp_path / "operator-change"
    other.touch()
    assert not boot._refresh_clean(tmp_path)
    other.unlink()
    boot._git(tmp_path, "add", "--", ".github/copilot/settings.local.json")
    assert not boot._refresh_clean(tmp_path)


def test_target_gate_includes_alias_and_physical_host(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    (tmp_path / "machines.yaml").write_text(
        "machines:\n  fixture-host:\n    hostname: fixture-host\n    alias: local-alias\n",
        encoding="utf-8",
    )
    with patch("platform.node", return_value="fixture-host"):
        machines = target_machines(tmp_path, config)
    assert machines[0] == "local-alias"
    assert "fixture-host" in machines and "foreign-host" not in machines


def test_inherited_git_selectors_do_not_redirect_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target, foreign = tmp_path / "target", tmp_path / "foreign"
    for path in (target, foreign):
        path.mkdir()
        boot._git(path, "init", "--quiet")
    for key, path in (("GIT_DIR", foreign / ".git"), ("GIT_WORK_TREE", foreign),
                      ("GIT_INDEX_FILE", foreign / ".git/index"),
                      ("GIT_OBJECT_DIRECTORY", foreign / ".git/objects")):
        monkeypatch.setenv(key, str(path))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'credential.helper=fixture-helper'")
    assert Path(boot._git(target, "rev-parse", "--show-toplevel")).samefile(target)
    assert boot._git(target, "config", "--get", "credential.helper") == "fixture-helper"
    (target / "selected").write_text("fixture", encoding="utf-8")
    boot._git(target, "add", "--", "selected")
    assert boot._git(target, "ls-files") == "selected"
    assert not (foreign / ".git/index").exists()


def test_register_reopen_and_select_pin(tmp_path: Path) -> None:
    root = tmp_path / "footprint"
    source = tmp_path / "src"
    harness = source / "example"
    harness.mkdir(parents=True)
    boot._git(harness, "init", "--quiet")
    config = harness / ".copilot-extensions" / "config.yaml"
    config.parent.mkdir()
    pin = "a" * 40
    config.write_text(f"current_version: {pin}\n", encoding="utf-8")
    for _ in range(2):
        selected = boot.first_registration(root, source, str(harness))
        assert selected.samefile(harness)
        assert runtime_source_repository.read(selected, default_repository=source_config.DEFAULT_REPO)[
            "reference"
        ] == pin
    other = tmp_path / "other" / harness.name
    other.mkdir(parents=True)
    boot._git(other, "init", "--quiet")
    with pytest.raises(ValueError, match="another checkout"):
        boot.first_registration(root, source, str(other))
    assert registered_suite.registrations(root)[1]["example"].samefile(harness)


@pytest.mark.parametrize("requested", [None, "example/default"])
def test_refreshes_every_remote_not_already_selected(tmp_path: Path, requested: str | None) -> None:
    anchors = {name: tmp_path / name for name in ("default", "local", "other")}
    rows = {"repos": {"default": {"remote": "example/default"}, "local": {},
                     "other": {"remote": "example/other"}}}
    with (
        patch.object(registered_suite, "registrations", return_value=("default", anchors)),
        patch("worktree_manager.harness_state.repos_registry", return_value=rows),
        patch.object(boot, "acquire_checkout") as refresh,
    ):
        assert boot.refresh_registrations(tmp_path, tmp_path, requested) == anchors["default"]
    expected = ["other"] if requested else ["default", "other"]
    assert [call.args for call in refresh.call_args_list] == [
        (tmp_path, anchors[name], "https://github.com/example/" + name) for name in expected
    ]


def test_refresh_registrations_backfills_missing_footprint_json_for_migrated_registry(tmp_path: Path) -> None:
    import json
    from worktree_manager import harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    harness = srcroot / "sample-harness"
    knowledge = srcroot / "sample-knowledge"
    for checkout in (harness, knowledge):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {"sample-harness": {}, "sample-knowledge": {}}}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "sample-harness": {"class": "worktree", platform_key: str(harness)},
            "sample-knowledge": {"class": "knowledge", platform_key: str(knowledge)},
        }}),
        encoding="utf-8",
    )
    (registry / "config.yaml").write_text("theme: default\n", encoding="utf-8")

    selected = boot.refresh_registrations(root, srcroot, None)
    assert selected.samefile(harness)
    receipt = json.loads((registry / "footprint.json").read_text(encoding="utf-8"))
    assert receipt == {
        "schema": "copilot-extensions.suite-footprint",
        "version": 1,
        "root": str(root),
        "default_project": "sample-harness",
        "srcroot": str(srcroot),
    }
    assert boot.reconcile_migrated_receipt(root, srcroot) is False
    # Existing receipt short-circuits before srcroot validation (e.g., relative/unused srcroot).
    assert boot.reconcile_migrated_receipt(root, Path("unused-relative-srcroot")) is False


def test_reconcile_migrated_receipt_refuses_ambiguous_projects_and_preserves_corrupt_receipt(
    tmp_path: Path,
) -> None:
    import json
    from worktree_manager import harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    one, two = srcroot / "alpha", srcroot / "beta"
    for checkout in (one, two):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {"alpha": {}, "beta": {}}}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "alpha": {"class": "worktree", platform_key: str(one)},
            "beta": {"class": "worktree", platform_key: str(two)},
        }}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="ambiguous default project"):
        boot.refresh_registrations(root, srcroot, None)
    assert not (registry / "footprint.json").exists()

    # Corrupted existing footprint.json must never be overwritten or bypassed.
    (registry / "footprint.json").write_text('{"schema":"wrong","version":1}\n', encoding="utf-8")
    assert boot.reconcile_migrated_receipt(root, srcroot) is False
    with pytest.raises(ValueError, match="Footprint identity mismatch"):
        boot.refresh_registrations(root, srcroot, None)


@pytest.mark.parametrize("secondary_remote", [
    "https://git.example.com/org/secondary-project.git",
    "ssh://git@git.example.com/org/secondary-project.git",
    "git@git.example.com:org/secondary-project.git",
    "git.example.com:org/secondary-project.git",
    "git@[2001:db8::1]:org/secondary-project.git",
    "git@git_work:org/secondary-project.git",
    "git@a:org/secondary-project.git",
])
def test_refresh_registrations_and_pairing_preserve_local_checkouts_with_other_host_remotes(
    tmp_path: Path, secondary_remote: str,
) -> None:
    import json
    from worktree_manager import bootstrap_pairing, harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    primary = srcroot / "primary-harness"
    secondary = srcroot / "secondary-project"
    for checkout in (primary, secondary):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")
    boot._git(secondary, "remote", "add", "origin", secondary_remote)

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {"primary-harness": {}, "secondary-project": {}}}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "primary-harness": {"class": "worktree", platform_key: str(primary)},
            "secondary-project": {
                "class": "worktree",
                platform_key: str(secondary),
                "remote": secondary_remote,
            },
        }}),
        encoding="utf-8",
    )
    (registry / "footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.suite-footprint",
            "version": 1,
            "root": str(root),
            "default_project": "primary-harness",
            "srcroot": str(srcroot),
        }),
        encoding="utf-8",
    )

    selected = boot.refresh_registrations(root, srcroot, str(primary))
    assert selected.samefile(primary)

    onedrive = tmp_path / "onedrive"
    onedrive.mkdir()
    assert bootstrap_pairing.select(
        root / "repos" / "secondary-project" / "config.yaml",
        secondary_remote,
        None,
        onedrive,
    ) == ("absent", None)
    # remember_bound skips portable persistence cleanly for other-host harness remotes.
    bootstrap_pairing.remember_bound(
        root / "repos" / "secondary-project" / "config.yaml",
        secondary_remote,
        "https://github.com/example/knowledge",
        onedrive,
        registered_knowledge=secondary,
    )
    assert not (onedrive / "Apps").exists()


@pytest.mark.parametrize("bad_remote", [
    "https://user:secret@git.example.com/org/secondary.git",
    "https://github.com/org/repo/extra/path",
    "C:/local/secondary",
])
def test_refresh_registrations_still_rejects_credential_bearing_and_malformed_github_remotes(
    tmp_path: Path, bad_remote: str,
) -> None:
    import json
    from worktree_manager import harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    primary = srcroot / "primary-harness"
    secondary = srcroot / "secondary-project"
    for checkout in (primary, secondary):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {"primary-harness": {}, "secondary-project": {}}}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "primary-harness": {"class": "worktree", platform_key: str(primary)},
            "secondary-project": {
                "class": "worktree",
                platform_key: str(secondary),
                "remote": bad_remote,
            },
        }}),
        encoding="utf-8",
    )
    (registry / "footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.suite-footprint",
            "version": 1,
            "root": str(root),
            "default_project": "primary-harness",
            "srcroot": str(srcroot),
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        boot.refresh_registrations(root, srcroot, str(primary))


@pytest.mark.parametrize(("remote", "expected_name"), [
    ("https://dev.azure.com/example/project/_git/records", "records"),
    ("https://dev.azure.com/example/project/_git/records.git", "records"),
    ("https://dev.azure.com/example/project/_git/_optimized/records", "records"),
    ("https://example.visualstudio.com/project/_git/records", "records"),
    ("https://example.visualstudio.com/project/_git/_optimized/records", "records"),
    ("https://example.visualstudio.com/DefaultCollection/project/_git/records", "records"),
    ("https://example.visualstudio.com/DefaultCollection/project/_git/records.git", "records"),
    ("https://example.visualstudio.com/DefaultCollection/project/_git/_optimized/records", "records"),
    ("https://example.visualstudio.com/DefaultCollection/My%20Project/_git/records", "records"),
    ("https://example.visualstudio.com/DefaultCollection/_git/records", "records"),
    ("https://example.visualstudio.com/DefaultCollection/_git/_optimized/records", "records"),
])
def test_repository_remote_accepts_azure_repos_defaultcollection_and_optimized_urls(
    remote: str, expected_name: str,
) -> None:
    assert boot.repository_remote(remote) == (expected_name, remote)


@pytest.mark.parametrize("bad_remote", [
    "https://example.visualstudio.com/OtherCollection/project/_git/records",
    "https://example.visualstudio.com/DefaultCollection/DefaultCollection/project/_git/records",
    "https://example.visualstudio.com/DefaultCollection/project/_git/other/records",
    "https://example.visualstudio.com/DefaultCollection/project/_git/_optimized",
    "https://example.visualstudio.com/DefaultCollection/project/_git/_optimized/extra/records",
    "https://example.visualstudio.com//project/_git/records",
    "https://dev.azure.com/DefaultCollection/example/project/_git/records",
    "https://dev.azure.com/example/project/_git/other/records",
    "https://dev.azure.com/example/project/_git/_optimized/extra/records",
    "https://user:secret@example.visualstudio.com/DefaultCollection/project/_git/records",
    "https://example.visualstudio.com/DefaultCollection/project/_git/records?api-version=7.0",
    "https://example.visualstudio.com/DefaultCollection/project/_git/records#fragment",
    "http://example.visualstudio.com/DefaultCollection/project/_git/records",
])
def test_repository_remote_rejects_malformed_azure_repos_urls(bad_remote: str) -> None:
    with pytest.raises(ValueError):
        boot.repository_remote(bad_remote)


def test_acquire_checkout_dirty_error_includes_checkout_path(tmp_path: Path) -> None:
    srcroot = tmp_path / "src"
    checkout = srcroot / "dirty-anchor"
    checkout.mkdir(parents=True)
    boot._git(checkout, "init", "--quiet")
    boot._git(checkout, "remote", "add", "origin", "https://github.com/example/dirty-anchor")
    (checkout / "untracked.txt").write_text("pending", encoding="utf-8")

    with pytest.raises(boot.DirtyCheckoutError) as exc_info:
        boot.acquire_checkout(srcroot, checkout, "https://github.com/example/dirty-anchor")
    assert isinstance(exc_info.value, ValueError)
    assert "Refusing to update a dirty checkout:" in str(exc_info.value)
    assert str(checkout) in str(exc_info.value)


def test_refresh_registrations_warns_and_skips_dirty_secondary_anchor_but_fails_dirty_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    import json
    from worktree_manager import harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    primary = srcroot / "primary-harness"
    secondary = srcroot / "secondary-wiki"
    clean_other = srcroot / "clean-other"
    for checkout, remote in (
        (primary, "https://github.com/example/primary-harness"),
        (secondary, "https://dev.azure.com/example/project/_git/secondary-wiki"),
        (clean_other, "https://github.com/example/clean-other"),
    ):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")
        boot._git(checkout, "remote", "add", "origin", remote)
    (secondary / "local-change.txt").write_text("dirty", encoding="utf-8")

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {
            "primary-harness": {}, "secondary-wiki": {}, "clean-other": {},
        }}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "primary-harness": {
                "class": "worktree", platform_key: str(primary),
                "remote": "https://github.com/example/primary-harness",
            },
            "secondary-wiki": {
                "class": "worktree", platform_key: str(secondary),
                "remote": "https://dev.azure.com/example/project/_git/secondary-wiki",
            },
            "clean-other": {
                "class": "worktree", platform_key: str(clean_other),
                "remote": "https://github.com/example/clean-other",
            },
        }}),
        encoding="utf-8",
    )
    (registry / "footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.suite-footprint",
            "version": 1,
            "root": str(root),
            "default_project": "primary-harness",
            "srcroot": str(srcroot),
        }),
        encoding="utf-8",
    )

    real_acquire = boot.acquire_checkout
    refreshed: list[Path] = []

    def stub_acquire(sr: Path, co: Path, rem: str) -> Path:
        if co in (primary, secondary):
            return real_acquire(sr, co, rem)
        refreshed.append(co)
        return co

    with patch.object(boot, "acquire_checkout", side_effect=stub_acquire):
        selected = boot.refresh_registrations(root, srcroot, str(primary))
        assert selected.samefile(primary)
        assert refreshed == [clean_other]
        stderr = capsys.readouterr().err
        assert "skipping refresh of dirty secondary anchor secondary-wiki" in stderr
        assert str(secondary) in stderr

        # Default harness anchor stays strict and fails closed with its exact path.
        (primary / "dirty-default.txt").write_text("dirty", encoding="utf-8")
        with pytest.raises(boot.DirtyCheckoutError) as exc_info:
            boot.refresh_registrations(root, srcroot, None)
        assert str(primary) in str(exc_info.value)

        # Secondary anchor with a mismatched origin still fails closed even when dirty.
        boot._git(secondary, "remote", "set-url", "origin", "https://github.com/example/wrong-origin")
        with pytest.raises(ValueError, match="different origin"):
            boot.refresh_registrations(root, srcroot, str(primary))


@pytest.mark.parametrize("failure_kind", ["timeout", "called-process-error"])
def test_refresh_registrations_warns_and_skips_secondary_timeout_and_git_error_but_fails_default(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure_kind: str,
) -> None:
    import json
    import subprocess
    from worktree_manager import harness_state

    root = tmp_path / "footprint"
    registry = root / "registry"
    registry.mkdir(parents=True)
    srcroot = tmp_path / "src"
    primary = srcroot / "primary-harness"
    secondary = srcroot / "secondary-large"
    clean_other = srcroot / "clean-other"
    for checkout, remote in (
        (primary, "https://github.com/example/primary-harness"),
        (secondary, "https://dev.azure.com/example/project/_git/secondary-large"),
        (clean_other, "https://github.com/example/clean-other"),
    ):
        checkout.mkdir(parents=True)
        boot._git(checkout, "init", "--quiet")
        boot._git(checkout, "remote", "add", "origin", remote)

    platform_key = harness_state._platform_key()
    (registry / "projects.yaml").write_text(
        json.dumps({"projects": {
            "primary-harness": {}, "secondary-large": {}, "clean-other": {},
        }}),
        encoding="utf-8",
    )
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {
            "primary-harness": {
                "class": "worktree", platform_key: str(primary),
                "remote": "https://github.com/example/primary-harness",
            },
            "secondary-large": {
                "class": "worktree", platform_key: str(secondary),
                "remote": "https://dev.azure.com/example/project/_git/secondary-large",
            },
            "clean-other": {
                "class": "worktree", platform_key: str(clean_other),
                "remote": "https://github.com/example/clean-other",
            },
        }}),
        encoding="utf-8",
    )
    (registry / "footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.suite-footprint",
            "version": 1,
            "root": str(root),
            "default_project": "primary-harness",
            "srcroot": str(srcroot),
        }),
        encoding="utf-8",
    )

    def make_error() -> Exception:
        if failure_kind == "timeout":
            return subprocess.TimeoutExpired(["git", "fetch"], 180)
        return subprocess.CalledProcessError(128, ["git", "merge", "--ff-only", "FETCH_HEAD"])

    refreshed: list[Path] = []
    fail_targets: set[Path] = {secondary}

    def stub_acquire(sr: Path, co: Path, rem: str) -> Path:
        if co in fail_targets:
            raise make_error()
        refreshed.append(co)
        return co

    with patch.object(boot, "acquire_checkout", side_effect=stub_acquire):
        selected = boot.refresh_registrations(root, srcroot, str(primary))
        assert selected.samefile(primary)
        assert refreshed == [clean_other]
        stderr = capsys.readouterr().err
        assert "skipping refresh of secondary anchor secondary-large" in stderr
        assert str(secondary) in stderr
        if failure_kind == "timeout":
            assert "timed out after 180s" in stderr
        else:
            assert "git exited 128" in stderr

        # Default harness anchor stays strict for both TimeoutExpired and CalledProcessError.
        fail_targets.add(primary)
        if failure_kind == "timeout":
            with pytest.raises(subprocess.TimeoutExpired):
                boot.refresh_registrations(root, srcroot, None)
        else:
            with pytest.raises(subprocess.CalledProcessError):
                boot.refresh_registrations(root, srcroot, None)


