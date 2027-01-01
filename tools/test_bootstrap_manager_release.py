"""Current-footprint preparation shares release verification, not layout export."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from unittest.mock import Mock

import pytest

import bootstrap_manager_release as release
import artifact_release_discovery as discovery
import local_install_source as source
from promotion_source_history import PIPELINE_STATE_PATH


@pytest.fixture(autouse=True)
def published_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        source.preparation, "_git",
        lambda *_args, **_kwargs: PIPELINE_STATE_PATH,
    )


def test_source_before_wheel_channel_preserves_legacy_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(source.preparation, "_git", lambda *_args, **_kwargs: "")
    monkeypatch.setattr(
        discovery, "discover_promoted_source",
        lambda *_args, **_kwargs: pytest.fail("no release provenance"),
    )
    with pytest.raises(release.ReleaseInputsUnavailable, match="predates"):
        release.prepare_snapshot(
            tmp_path, "a" * 40, "example/repository", tmp_path / "output",
            tmp_path / "uv", time.monotonic() + 60, component="worktree-manager",
        )
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize("artifacts", [None, []])
def test_missing_release_inputs_are_typed_before_source_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifacts: list[dict[str, Any]] | None,
) -> None:
    monkeypatch.setattr(
        discovery, "discover_promoted_source",
        lambda *_args, **_kwargs: None if artifacts is None else ({"artifacts": artifacts}, {}),
    )
    monkeypatch.setattr(source, "compose", lambda *_args, **_kwargs: pytest.fail("no artifact"))
    with pytest.raises(release.ReleaseInputsUnavailable):
        release.prepare_snapshot(
            tmp_path, "a" * 40, "example/repository", tmp_path / "output",
            tmp_path / "uv", time.monotonic() + 60, component="worktree-manager",
        )


def test_ambiguous_release_is_failure_not_unavailability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        discovery, "discover_promoted_source", lambda *_args, **_kwargs: (
            {"artifacts": [{"component": "worktree-manager"}] * 2}, {},
        ),
    )
    with pytest.raises(ValueError, match="ambiguous") as caught:
        release.prepare_snapshot(
            tmp_path, "a" * 40, "example/repository", tmp_path / "output",
            tmp_path / "uv", time.monotonic() + 60, component="worktree-manager",
        )
    assert not isinstance(caught.value, release.ReleaseInputsUnavailable)


@pytest.mark.parametrize("failure", [None, "absent", "verification"])
def test_snapshot_entry_does_not_export_or_hide_verification_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    failure: str | None,
) -> None:
    deadline = time.monotonic() + 60
    snapshot = tmp_path / "output/profile/snapshot"
    calls: list[str] = []

    def prepare(
        checkout: Path, commit: str, repository: str, output: Path, uv: Path,
        budget: float, **options: Any,
    ) -> Path:
        assert (checkout, commit, repository, output, uv, budget) == (
            tmp_path, "a" * 40, "example/repository", tmp_path / "output", tmp_path / "uv", deadline,
        )
        assert options == {"component": "worktree-manager", "extras": ()}
        calls.append("snapshot")
        if failure:
            error = release.ReleaseInputsUnavailable if failure == "absent" else ValueError
            raise error("controlled release outcome")
        return snapshot

    monkeypatch.setattr(release, "prepare_snapshot", prepare)
    monkeypatch.setattr(release, "prepare", lambda *_args, **_kwargs: pytest.fail("no footprint export"))
    arguments = [
        "--checkout", str(tmp_path), "--commit", "a" * 40,
        "--repository", "example/repository", "--output", str(tmp_path / "output"),
        "--component", "worktree-manager", "--snapshot",
        "--uv", str(tmp_path / "uv"), "--deadline", str(deadline),
    ]
    if failure == "verification":
        with pytest.raises(ValueError, match="controlled release outcome"):
            release.main(arguments)
    else:
        assert release.main(arguments) == (3 if failure else 0)
        output = capsys.readouterr()
        if failure:
            assert output.out == "" and "unavailable" in output.err
        else:
            assert json.loads(output.out) == {"snapshot": str(snapshot)}
    assert calls == ["snapshot"]


@pytest.mark.parametrize(("components", "flags", "expected"), [
    (["chat-service"], [], {"chat-service": ()}),
    (["chat-service"], ["--chat-host"], {"chat-service": ("service",)}),
    (["agent-index", "chat-service"], ["--index-host", "--chat-host"],
     {"agent-index": ("server", "store"), "chat-service": ("service",)}),
    (["agent-index", "chat-service"], ["--index-host"],
     {"agent-index": ("server", "store"), "chat-service": ()}),
])
def test_host_flags_select_only_their_component_extras(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    components: list[str], flags: list[str], expected: dict[str, tuple[str, ...]],
) -> None:
    import application_footprint

    seen: dict[str, tuple[str, ...]] = {}

    def prepare(*_args: Any, component: str, extras: tuple[str, ...]) -> Path:
        seen[component] = extras
        return tmp_path / component

    monkeypatch.setattr(release, "prepare_snapshot", prepare)
    monkeypatch.setattr(application_footprint, "export", lambda *_args, **_kwargs: "footprint")
    arguments = [
        "--checkout", str(tmp_path), "--commit", "a" * 40,
        "--repository", "example/repository", "--output", str(tmp_path / "output"),
        "--uv", str(tmp_path / "uv"), "--deadline", str(time.monotonic() + 60), *flags,
    ]
    for component in components:
        arguments.extend(["--component", component])
    assert release.main(arguments) == 0
    assert seen == expected
    assert capsys.readouterr().out.strip() == "footprint"


@pytest.mark.parametrize(("flag", "component", "message"), [
    ("--chat-host", "agent-index", "--chat-host requires chat-service"),
    ("--index-host", "chat-service", "--index-host requires agent-index"),
])
def test_host_flag_requires_its_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    flag: str, component: str, message: str,
) -> None:
    monkeypatch.setattr(release, "prepare_snapshot", lambda *_a, **_k: pytest.fail("refused first"))
    with pytest.raises(SystemExit) as caught:
        release.main([
            "--checkout", str(tmp_path), "--commit", "a" * 40,
            "--repository", "example/repository", "--output", str(tmp_path / "output"),
            "--uv", str(tmp_path / "uv"), "--component", component, flag,
        ])
    assert caught.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(("runner", "frozen", "message"), [
    ("self-hosted", True, "only for GitHub-hosted runners"),
    (None, True, "only for GitHub-hosted runners"),
    ("github-hosted", False, "--toolchain-source requires a component roster and --frozen-seeds"),
])
def test_public_toolchain_is_refused_off_hosted_runners_and_outside_frozen_preparation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    runner: str | None, frozen: bool, message: str,
) -> None:
    import application_footprint

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if runner is None:
        monkeypatch.delenv("RUNNER_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("RUNNER_ENVIRONMENT", runner)
    monkeypatch.setattr(release, "prepare_snapshot", lambda *_a, **_k: pytest.fail("refused first"))
    monkeypatch.setattr(application_footprint, "prepare_frozen", lambda *_a, **_k: pytest.fail("refused first"))
    with pytest.raises(SystemExit) as caught:
        release.main([
            "--checkout", str(tmp_path), "--commit", "a" * 40,
            "--repository", "example/repository", "--output", str(tmp_path / "output"),
            "--uv", str(tmp_path / "uv"), "--component", "worktree-manager",
            *(["--frozen-seeds", "b" * 40, "c" * 40] if frozen else []),
            "--toolchain-source", "seasoned-public",
        ])
    assert caught.value.code == 2
    assert message in capsys.readouterr().err
    assert not (tmp_path / "output").exists()


@pytest.mark.parametrize(("flags", "policy"), [
    ([], "governed"), (["--toolchain-source", "seasoned-public"], "seasoned-public"),
])
def test_frozen_preparation_builds_with_the_selected_toolchain_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    flags: list[str], policy: str,
) -> None:
    import application_footprint

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    seen: dict[str, Any] = {}

    def prepare(*_args: Any, **options: Any) -> dict[str, str]:
        seen.update(options)
        return {"worktree-manager": str(tmp_path / "snapshot")}

    monkeypatch.setattr(application_footprint, "prepare_frozen", prepare)
    monkeypatch.setattr(application_footprint, "export_prepared", lambda *_a, **_k: "footprint")
    assert release.main([
        "--checkout", str(tmp_path), "--commit", "a" * 40,
        "--repository", "example/repository", "--output", str(tmp_path / "output"),
        "--uv", str(tmp_path / "uv"), "--deadline", str(time.monotonic() + 60),
        "--component", "worktree-manager", "--frozen-seeds", "b" * 40, "c" * 40, *flags,
    ]) == 0
    assert seen["source_policy"] == policy
    assert capsys.readouterr().out.strip() == "footprint"


@pytest.mark.parametrize("binary", [False, True])
@pytest.mark.parametrize("stream", ["stdout", "stderr"])
@pytest.mark.parametrize("warning", [
    "could not mint the configured account token", "using ambient auth",
])
def test_scoped_github_reader_refuses_ambient_account_fallback(
    monkeypatch: pytest.MonkeyPatch, binary: bool, stream: str, warning: str,
) -> None:
    seen: list[tuple[list[str], bool]] = []

    def run(command: list[str], **options: Any) -> subprocess.CompletedProcess[Any]:
        seen.append((command, options["text"]))
        output = warning if stream == "stdout" else "private result"
        error = warning if stream == "stderr" else ""
        return subprocess.CompletedProcess(
            command, 1 if stream == "stdout" else 0,
            output.encode("utf-8") if binary else output,
            error.encode("utf-8") if binary else error,
        )

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError, match="Repository-scoped GitHub authentication is unavailable"):
        reader = release._github_runner(["scoped-engine", "repos", "gh", "example/repository", "--"])
        if binary:
            reader(["api", "user"], binary=True)
        else:
            reader(["api", "user"])
    assert seen == [
        (["scoped-engine", "repos", "gh", "example/repository", "--", "api", "user"], not binary),
    ]


def test_scoped_binary_reader_does_not_decode_or_inspect_the_asset_body(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for padding in (0, 128 << 10):
        asset = b"PK\x03\x04" + b"\0" * padding + b"using ambient auth\xff"
        monkeypatch.setattr(
            subprocess, "run",
            lambda command, **_options: subprocess.CompletedProcess(command, 0, asset, b""),
        )
        reader = release._github_runner(["scoped-engine", "repos", "gh", "example/repository", "--"])
        assert reader(["api", "asset"], binary=True).stdout == asset


def test_scoped_text_reader_preserves_successful_response_content(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = json.dumps({"description": "could not mint; using ambient auth"})
    monkeypatch.setattr(
        subprocess, "run",
        lambda command, **_options: subprocess.CompletedProcess(command, 0, content, ""),
    )
    reader = release._github_runner(["scoped-engine", "repos", "gh", "example/repository", "--"])
    assert reader(["api", "metadata"]).stdout == content


def test_release_discovery_and_attestation_share_scoped_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = Mock()
    seen: list[Path] = []

    def discover(_directory: Path, **options: Any) -> None:
        assert options["runner"] is client
        options["verify_subject"](tmp_path / "subject", repository="example/repository")
        return None

    def verify(path: Path, **options: Any) -> None:
        assert options == {"repository": "example/repository", "runner": client}
        seen.append(path)

    monkeypatch.setattr(discovery, "discover_promoted_source", discover)
    monkeypatch.setattr(release, "verify_attestation_subject", verify)
    with pytest.raises(release.ReleaseInputsUnavailable):
        release.prepare_snapshot(
            tmp_path, "a" * 40, "example/repository", tmp_path / "output",
            tmp_path / "uv", time.monotonic() + 60, component="worktree-manager", runner=client,
        )
    assert seen == [tmp_path / "subject"]


def test_prepare_snapshot_atomically_claims_output_after_preparing_parents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "nested" / "snapshot-out"
    owner = source.preparation_process.procutil_module("_daemon_instance_owner")
    real_prepare_parent = source.preparation._private_output_directory
    real_mkdir_private = owner.mkdir_private
    events: list[tuple[str, Path]] = []

    def intercept_parent(path: Path) -> None:
        events.append(("parent", path))
        real_prepare_parent(path)
        # Simulate a concurrent preparation winning the output directory before claim.
        output.mkdir()
        (output / "concurrent.txt").write_text("other-attempt", encoding="utf-8")

    def intercept_claim(path: Path, *, exist_ok: bool = False) -> None:
        events.append(("claim", path))
        real_mkdir_private(path, exist_ok=exist_ok)

    monkeypatch.setattr(source.preparation, "_private_output_directory", intercept_parent)
    monkeypatch.setattr(owner, "mkdir_private", intercept_claim)
    monkeypatch.setattr(
        discovery, "discover_promoted_source",
        lambda *_args, **_kwargs: pytest.fail("concurrent existing output must fail before discovery"),
    )
    with pytest.raises(FileExistsError):
        release.prepare_snapshot(
            tmp_path, "a" * 40, "example/repository", output,
            tmp_path / "uv", time.monotonic() + 60, component="worktree-manager",
        )
    assert events == [("parent", output.parent), ("claim", output.parent), ("claim", output)]
    assert (output / "concurrent.txt").read_text(encoding="utf-8") == "other-attempt"
    assert not (output / "release").exists()


def test_copied_snapshot_entry_recognizes_source_before_wheel_channel(tmp_path: Path) -> None:
    from materialize_launch_wrapper_assets import materialize_into

    root = Path(__file__).resolve().parents[1]
    package = tmp_path / "package"
    package.mkdir()
    report = materialize_into(
        source_consumer_dir=root / "worktree-manager",
        dest_consumer_dir=package / "_runtime_assets", canonical_root=root, dest_root=package,
    )
    assert report and all(row.startswith("OK ") for row in report), report
    checkout = tmp_path / "source"
    checkout.mkdir()
    (checkout / "README.md").write_text("Legacy source fixture\n")

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", "-C", str(checkout), *arguments],
            check=True, capture_output=True, text=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return result.stdout.strip()

    git("init", "--quiet")
    git("add", "README.md")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
        "commit", "--quiet", "-m", "Legacy source")
    entry = package / "_runtime_assets/scripts/runtime-input-provider/tools/bootstrap_manager_release.py"
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
    }
    result = subprocess.run(
        [
            sys.executable, "-I", "-B", str(entry),
            "--checkout", str(checkout), "--commit", git("rev-parse", "HEAD"),
            "--repository", "example/repository", "--component", "worktree-manager",
            "--snapshot", "--output", str(tmp_path / "output"),
            "--uv", str(tmp_path / "unused-uv"), "--deadline", str(time.monotonic() + 30),
        ],
        cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert result.stdout == "" and "predates the published wheel channel" in result.stderr
    assert not (tmp_path / "output").exists()


def _make_local_promoted_folder(
    root: Path, *, commit: str = "a" * 40, tree: str = "b" * 40, gen_id: str = "gen-001",
    with_marketplace: bool = True,
) -> tuple[Path, Path]:
    gen = root / "generations" / gen_id
    (gen / "apps" / "worktree-manager").mkdir(parents=True)
    (gen / "wheels" / "worktree-manager").mkdir(parents=True)
    (gen / "source" / ".github" / "plugin").mkdir(parents=True)
    (gen / "source" / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": []}), encoding="utf-8",
    )
    if with_marketplace:
        (gen / "marketplace" / ".github" / "plugin").mkdir(parents=True)
        (gen / "marketplace" / ".github" / "plugin" / "marketplace.json").write_text(
            json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
            encoding="utf-8",
        )
        (gen / "marketplace" / "plugins" / "efforts").mkdir(parents=True)
        (gen / "marketplace" / "plugins" / "efforts" / "plugin.json").write_text(
            json.dumps({"name": "efforts", "runtimeScope": "none"}), encoding="utf-8",
        )
        (gen / "marketplace" / "plugins" / "efforts" / "scripts").mkdir(parents=True)
        helper_sh = gen / "marketplace" / "plugins" / "efforts" / "scripts" / "run.sh"
        helper_sh.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        if os.name != "nt":
            helper_sh.chmod(0o755)
    install_source = {
        "schema": "copilot-extensions.install-source",
        "version": 1,
        "kind": "source",
        "source_commit": commit,
        "source_tree": tree,
        "projects": {"standalone:worktree-manager": {"wheels": "wheels/worktree-manager"}},
    }
    (gen / "install-source.json").write_text(json.dumps(install_source), encoding="utf-8")
    gen_manifest = {
        "schema": "copilot-extensions.promoted-footprint",
        "version": 1,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": tree,
        "apps": ["worktree-manager"],
        "wheels_dir": "wheels",
    }
    (gen / "promoted-footprint.json").write_text(json.dumps(gen_manifest), encoding="utf-8")
    root_manifest = {
        **gen_manifest,
        "generation_dir": f"generations/{gen_id}",
        "wheels_dir": f"generations/{gen_id}/wheels",
    }
    (root / "promoted-footprint.json").write_text(json.dumps(root_manifest), encoding="utf-8")
    return root, gen


def test_local_promoted_footprint_consumes_local_wheels_without_github(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import application_footprint
    import local_install_profile as profiles

    commit = "1" * 40
    folder, gen = _make_local_promoted_folder(tmp_path / "local-promoted", commit=commit)
    monkeypatch.setattr(
        discovery, "discover_promoted_source",
        lambda *_a, **_k: pytest.fail("local promoted footprint must not query GitHub releases"),
    )
    monkeypatch.setattr(
        source, "compose",
        lambda *_a, **_k: pytest.fail("local promoted footprint must not compose from Git"),
    )
    monkeypatch.setattr(
        source.preparation, "_git",
        lambda *_a, **_k: pytest.fail("local promoted footprint must not invoke Git"),
    )

    seen_profiles: list[tuple[Path, str, tuple[str, ...]]] = []

    def fake_prepare_lock(
        snapshot: Path, out: Path, *, uv: str, deadline: float,
        prepare_profile: bool = False, component: str = "worktree-manager",
        extras: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        assert snapshot == gen
        assert prepare_profile is True
        seen_profiles.append((snapshot, component, extras))
        snap = out / "snapshot"
        snap.mkdir(parents=True)
        return {"snapshot": str(snap)}

    monkeypatch.setattr(profiles, "prepare_registry_lock", fake_prepare_lock)
    monkeypatch.setattr(
        application_footprint, "export_prepared",
        lambda snapshots, out, *, published_applications, deadline: out / "footprint",
    )

    # 1. --snapshot mode via CLI
    assert release.main([
        "--local-promoted-footprint", str(folder), "--commit", commit,
        "--component", "worktree-manager", "--snapshot",
        "--output", str(tmp_path / "out-snap"), "--uv", str(tmp_path / "uv"),
        "--deadline", str(time.monotonic() + 60),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "snapshot": str(tmp_path / "out-snap" / "profile" / "snapshot"),
    }

    # 2. --component mode via CLI (with --published-applications)
    assert release.main([
        "--local-promoted-footprint", str(folder), "--commit", commit,
        "--component", "worktree-manager", "--published-applications",
        "--output", str(tmp_path / "out-comp"), "--uv", str(tmp_path / "uv"),
        "--deadline", str(time.monotonic() + 60),
    ]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "out-comp" / "footprint")

    # 3. Default Manager footprint mode via CLI
    assert release.main([
        "--local-promoted-footprint", str(folder),
        "--output", str(tmp_path / "out-default"), "--uv", str(tmp_path / "uv"),
        "--deadline", str(time.monotonic() + 60),
    ]) == 0
    assert capsys.readouterr().out.strip() == str(tmp_path / "out-default" / "footprint")

    # 4. --marketplace mode via CLI exports marketplace/ (including payload-only plugins)
    assert release.main([
        "--local-promoted-footprint", str(folder), "--commit", commit,
        "--marketplace", "--output", str(tmp_path / "out-market"),
        "--deadline", str(time.monotonic() + 60),
    ]) == 0
    assert (tmp_path / "out-market" / "plugins" / "efforts" / "plugin.json").is_file()
    exported_script = tmp_path / "out-market" / "plugins" / "efforts" / "scripts" / "run.sh"
    assert exported_script.is_file()
    if os.name != "nt":
        assert exported_script.stat().st_mode & 0o111
    assert len(seen_profiles) == 3

    # 5. --snapshots batched portfolio mode with --application-extras (e.g. Containers provider-exec)
    (gen / "apps" / "agent-containers").mkdir(parents=True)
    gen_manifest_path = gen / "promoted-footprint.json"
    gen_manifest = json.loads(gen_manifest_path.read_text(encoding="utf-8"))
    gen_manifest["apps"] = ["worktree-manager", "agent-containers"]
    gen_manifest_path.write_text(json.dumps(gen_manifest), encoding="utf-8")
    root_manifest_path = folder / "promoted-footprint.json"
    root_manifest = json.loads(root_manifest_path.read_text(encoding="utf-8"))
    root_manifest["apps"] = ["worktree-manager", "agent-containers"]
    root_manifest_path.write_text(json.dumps(root_manifest), encoding="utf-8")
    assert release.main([
        "--local-promoted-footprint", str(folder), "--commit", commit,
        "--component", "worktree-manager", "--component", "agent-containers",
        "--snapshots",
        "--application-extras", json.dumps({"agent-containers": ["provider-exec"]}),
        "--output", str(tmp_path / "out-batch"), "--uv", str(tmp_path / "uv"),
        "--deadline", str(time.monotonic() + 60),
    ]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "worktree-manager": str(tmp_path / "out-batch" / "profiles" / "worktree-manager" / "snapshot"),
        "agent-containers": str(tmp_path / "out-batch" / "profiles" / "agent-containers" / "snapshot"),
    }
    assert seen_profiles[-2:] == [
        (gen, "worktree-manager", ()),
        (gen, "agent-containers", ("provider-exec",)),
    ]


def test_local_promoted_footprint_rejects_mismatch_raw_source_and_conflicting_flags(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    folder, gen = _make_local_promoted_folder(tmp_path / "local-promoted", commit="1" * 40)

    # Commit mismatch fails closed.
    with pytest.raises(ValueError, match="differs from requested"):
        release.prepare_local_snapshot(
            folder, tmp_path / "out-mismatch", tmp_path / "uv", time.monotonic() + 60,
            component="worktree-manager", expected_commit="2" * 40,
        )

    # Raw source directory fails closed.
    raw = tmp_path / "raw-source"
    (raw / ".changefiles").mkdir(parents=True)
    with pytest.raises(ValueError, match="raw source footprint"):
        release.prepare_local(
            raw, tmp_path / "out-raw", tmp_path / "uv", time.monotonic() + 60,
        )

    # Missing install-source.json fails closed.
    (gen / "install-source.json").unlink()
    with pytest.raises(ValueError, match="missing install-source.json"):
        release.prepare_local_snapshot(
            folder, tmp_path / "out-missing-src", tmp_path / "uv", time.monotonic() + 60,
            component="worktree-manager",
        )

    # Incompatible CLI combinations fail with usage error.
    with pytest.raises(SystemExit) as caught:
        release.main([
            "--local-promoted-footprint", str(folder), "--checkout", str(tmp_path),
            "--output", str(tmp_path / "out-conflict"),
        ])
    assert caught.value.code == 2
    assert "cannot be combined" in capsys.readouterr().err


def test_local_promoted_footprint_translates_standalone_service_app_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import application_footprint
    import local_install_profile as profiles

    commit = "5" * 40
    folder, gen = _make_local_promoted_folder(tmp_path / "local-svc", commit=commit)
    (gen / "apps" / "agent-chat-service").mkdir(parents=True)
    gen_manifest = json.loads((gen / "promoted-footprint.json").read_text(encoding="utf-8"))
    gen_manifest["apps"] = ["worktree-manager", "agent-chat-service"]
    gen_manifest["applications"] = {
        "worktree-manager": {"component": "worktree-manager", "project_key": "worktree-manager"},
        "agent-chat-service": {"component": "chat-service", "project_key": "standalone:chat-service"},
    }
    (gen / "promoted-footprint.json").write_text(json.dumps(gen_manifest), encoding="utf-8")
    root_manifest = json.loads((folder / "promoted-footprint.json").read_text(encoding="utf-8"))
    root_manifest["apps"] = gen_manifest["apps"]
    root_manifest["applications"] = gen_manifest["applications"]
    (folder / "promoted-footprint.json").write_text(json.dumps(root_manifest), encoding="utf-8")

    prepared_components: list[tuple[str, tuple[str, ...]]] = []

    def fake_prepare_lock(
        snapshot: Path, out: Path, *, uv: str, deadline: float,
        prepare_profile: bool = False, component: str = "worktree-manager",
        extras: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        assert snapshot == gen
        prepared_components.append((component, extras))
        snap = out / "snapshot"
        snap.mkdir(parents=True)
        return {"snapshot": str(snap)}

    monkeypatch.setattr(profiles, "prepare_registry_lock", fake_prepare_lock)
    monkeypatch.setattr(
        application_footprint, "export_prepared",
        lambda snapshots, out, *, published_applications, deadline: out / "footprint",
    )
    release.prepare_local(
        folder, tmp_path / "out-svc", tmp_path / "uv", time.monotonic() + 60,
        components=("worktree-manager", "agent-chat-service", "chat-service"),
        extras={"agent-chat-service": ("service",)},
        expected_commit=commit,
    )
    assert prepared_components == [("worktree-manager", ()), ("chat-service", ("service",))]


def test_direct_generation_lease_blocks_concurrent_pruning(tmp_path: Path) -> None:
    import _local_promoted_footprint_fs as local_fs

    commit = "7" * 40
    folder, gen = _make_local_promoted_folder(tmp_path / "local-promoted", commit=commit, gen_id="gen-a")
    (folder / "generations" / ".gen-a.retired").write_text("0.0\n", encoding="utf-8")

    with release.lease_local_generation(gen, deadline=time.monotonic() + 60, expected_commit=commit) as (
        leased_root, manifest,
    ):
        assert leased_root == gen
        assert manifest["source_commit"] == commit
        # Concurrent pruning with expired retention cannot delete the leased direct generation.
        local_fs.prune_inactive_entries(folder, active_generation="gen-other", retain_retired_seconds=0.0)
        assert gen.is_dir()

    # After the lease is released, pruning removes the expired generation.
    local_fs.prune_inactive_entries(folder, active_generation="gen-other", retain_retired_seconds=0.0)
    assert not gen.exists()


def test_constant_target_lease_allows_concurrent_readers_and_blocks_exclusive_writer(tmp_path: Path) -> None:
    import _local_promoted_footprint_fs as local_fs

    commit = "8" * 40
    folder = tmp_path / "constant-promoted"
    (folder / "apps" / "worktree-manager").mkdir(parents=True)
    (folder / "wheels" / "worktree-manager").mkdir(parents=True)
    (folder / "source").mkdir(parents=True)
    (folder / "install-source.json").write_text(
        json.dumps({"source_commit": commit, "source_tree": "9" * 40, "projects": {}}),
        encoding="utf-8",
    )
    (folder / "promoted-footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint",
            "version": 1,
            "kind": "local-promotion",
            "source_commit": commit,
            "source_tree": "9" * 40,
            "apps": ["worktree-manager"],
            "wheels_dir": "wheels",
            "source_dir": "source",
            "install_source": "install-source.json",
        }),
        encoding="utf-8",
    )

    with release.lease_local_generation(folder, deadline=time.monotonic() + 60, expected_commit=commit) as (
        leased_root, manifest,
    ):
        assert leased_root == folder
        assert manifest["source_commit"] == commit
        # Second concurrent shared reader succeeds without deadlocking.
        with release.lease_local_generation(folder, deadline=time.monotonic() + 60, expected_commit=commit) as (
            nested_root, _,
        ):
            assert nested_root == folder
        # Exclusive writer cannot acquire the rw lease while a shared reader holds it.
        with pytest.raises(Exception):
            with local_fs.hold_footprint_lease(folder, exclusive=True, deadline=time.monotonic() + 0.15):
                pass

    # Once released, exclusive writer acquires cleanly.
    with local_fs.hold_footprint_lease(folder, exclusive=True, deadline=time.monotonic() + 5.0) as exclusive_root:
        assert exclusive_root == folder


def test_prepare_paths_emit_real_stderr_progress_without_polluting_stdout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-app preparation paths emit per-component start/ready/export progress
    to stderr while keeping stdout strictly machine-readable."""
    import application_footprint
    import local_install_profile as profiles

    commit = "9" * 40
    folder, gen = _make_local_promoted_folder(tmp_path / "local-prog", commit=commit)

    def fake_prepare_lock(
        snapshot: Path, out: Path, *, uv: str, deadline: float,
        prepare_profile: bool = False, component: str = "worktree-manager",
        extras: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        del snapshot, uv, deadline, prepare_profile, component, extras
        snap = out / "snapshot"
        snap.mkdir(parents=True)
        return {"snapshot": str(snap)}

    monkeypatch.setattr(profiles, "prepare_registry_lock", fake_prepare_lock)
    monkeypatch.setattr(
        application_footprint, "export_prepared",
        lambda snapshots, out, *, published_applications, deadline: out / "footprint",
    )

    rc = release.main([
        "--local-promoted-footprint", str(folder),
        "--commit", commit,
        "--output", str(tmp_path / "out-local"),
        "--uv", str(tmp_path / "uv"),
        "--component", "worktree-manager",
        "--component", "agent-worktrees",
    ])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == str(tmp_path / "out-local" / "footprint")
    assert "[prepare] (1/2) worktree-manager" in captured.err
    assert "[prepare] (1/2) worktree-manager: ready" in captured.err
    assert "[prepare] (2/2) agent-worktrees" in captured.err
    assert "[prepare] (2/2) agent-worktrees: ready" in captured.err
    assert "[prepare] exporting footprint (2 application(s))" in captured.err

    # Also verify --snapshots JSON stdout remains pure JSON while stderr emits progress.
    rc_snaps = release.main([
        "--local-promoted-footprint", str(folder),
        "--commit", commit,
        "--output", str(tmp_path / "out-snaps"),
        "--uv", str(tmp_path / "uv"),
        "--snapshots",
        "--component", "worktree-manager",
        "--component", "agent-worktrees",
    ])
    assert rc_snaps == 0
    captured_snaps = capsys.readouterr()
    parsed = json.loads(captured_snaps.out)
    assert set(parsed) == {"worktree-manager", "agent-worktrees"}
    assert "[prepare] (1/2) worktree-manager" in captured_snaps.err
    assert "[prepare] (2/2) agent-worktrees: ready" in captured_snaps.err
    assert gen.is_dir()


def test_observe_profile_progress_stops_at_first_missing_milestone(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When a sequential profile worker stalls on one component, each scan probes
    only the next missing milestone instead of scanning unstarted components."""
    import source_preparation_process as spp

    profiles_root = tmp_path / "profiles"
    (profiles_root / "app-0").mkdir(parents=True)
    components = tuple(f"app-{i}" for i in range(16))

    probed: list[Path] = []
    orig_is_dir = Path.is_dir
    orig_is_file = Path.is_file

    def counting_is_dir(self: Path) -> bool:
        probed.append(self)
        return orig_is_dir(self)

    def counting_is_file(self: Path) -> bool:
        probed.append(self)
        return orig_is_file(self)

    monkeypatch.setattr(Path, "is_dir", counting_is_dir)
    monkeypatch.setattr(Path, "is_file", counting_is_file)

    with spp.observe_profile_progress(
        profiles_root, components, enabled=True, poll_interval=None,
    ) as scan:
        for _ in range(5):
            scan()

    err = capsys.readouterr().err
    assert "[prepare] (1/16) app-0" in err
    assert "lock resolved" not in err
    # Tick 1 probes app-0 (True) + app-0/pylock.toml (False); ticks 2..5 probe only app-0/pylock.toml.
    assert probed == [
        profiles_root / "app-0",
        *(profiles_root / "app-0" / "pylock.toml" for _ in range(5)),
    ]


def test_prepare_released_snapshots_discovers_once_extracts_wheels_and_batches_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multi-component release consumption discovers once, composes finalized Main once,
    verifies every bundle, extracts wheels, and delegates to parallel prepare_applications."""
    import hashlib
    import zipfile
    import local_install_profile as profiles
    from types import SimpleNamespace

    commit, main_head = "a" * 40, "b" * 40
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    output = tmp_path / "out"
    discover_calls: list[str] = []
    compose_calls: list[dict[str, Any]] = []
    verified_components: list[str] = []
    batch_calls: list[dict[str, Any]] = []

    index = {
        "artifacts": [
            {"component": "worktree-manager", "version": "1.0.0", "filename": "wm.zip"},
            {"plugin": "agent-worktrees", "version": "2.0.0", "filename": "aw.zip"},
            {"plugin": "agent-bridge", "version": "3.0.0", "filename": "ab.zip"},
        ]
    }

    def fake_discover(release_dir: Path, **kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        discover_calls.append(kwargs["main_commit"])
        for zname, wname in (("wm.zip", "wm-1.0.0.whl"), ("aw.zip", "aw-2.0.0.whl"), ("ab.zip", "ab-3.0.0.whl")):
            with zipfile.ZipFile(release_dir / zname, "w") as zf:
                zf.writestr(wname, b"wheel-bytes-" + wname.encode("ascii"))
        return index, {}

    def fake_compose(
        repo: Path, src_commit: str, mh: str | None, inputs: Path, **kwargs: Any,
    ) -> dict[str, Any]:
        compose_calls.append({"commit": src_commit, "main_head": mh, **kwargs})
        (inputs / "source").mkdir(parents=True)
        return {
            "schema": "copilot-extensions.install-source", "version": 1,
            "kind": "main" if kwargs.get("finalized_main") else "source",
            "source_commit": src_commit, "source_tree": "c" * 40, "main_head": mh,
            "projects": {},
        }

    def fake_read_artifact(
        release_dir: Path, *, component: str, version: str, **kwargs: Any,
    ) -> tuple[dict[str, Any], str]:
        del release_dir, kwargs
        verified_components.append(component)
        wmap = {"standalone-worktree-manager": "wm-1.0.0.whl", "agent-worktrees": "aw-2.0.0.whl", "agent-bridge": "ab-3.0.0.whl"}
        return {"version": version, "wheels": [{"filename": wmap[component]}]}, "sha256:" + "0" * 64

    def fake_source_projects(
        tree: Path, record: dict[str, Any], projects: tuple[str, ...],
    ) -> tuple[dict[str, str], tuple[str, ...], dict[str, Path], dict[str, Any]]:
        del record
        payloads = {k: tree / k.removeprefix("standalone:") for k in projects}
        vmap = {"standalone:worktree-manager": "1.0.0", "agent-worktrees": "2.0.0", "agent-bridge": "3.0.0"}
        identities = {
            k: SimpleNamespace(
                package_version=vmap[k],
                document=lambda comp=k.removeprefix("standalone:"), ver=vmap[k]: {
                    "plugin": comp, "package_version": ver, "source_commit": commit, "source_tree": "c" * 40,
                },
            )
            for k in projects
        }
        return vmap, projects, payloads, identities

    def fake_prepare_apps(
        snapshot: Path, out: Path, components: list[str], *,
        extras: dict[str, list[str]], uv: str, deadline: float, source_record_sha256: str,
    ) -> dict[str, str]:
        del uv, deadline
        record = json.loads((snapshot / source.MANIFEST).read_text(encoding="utf-8"))
        assert hashlib.sha256(json.dumps(record, sort_keys=True).encode("utf-8")).hexdigest() == source_record_sha256
        assert "worktree-manager" in record["projects"]
        assert "agent-worktrees" in record["projects"]
        assert "agent-bridge" in record["projects"]
        assert (snapshot / "wheels" / "worktree-manager" / "wm-1.0.0.whl").is_file()
        assert (snapshot / "wheels" / "agent-worktrees" / "aw-2.0.0.whl").is_file()
        assert (snapshot / "wheels" / "agent-bridge" / "ab-3.0.0.whl").is_file()
        batch_calls.append({"components": components, "extras": extras})
        return {c: str(out / c / "snapshot") for c in components}

    monkeypatch.setattr(discovery, "discover_promoted_source", fake_discover)
    monkeypatch.setattr(source, "compose", fake_compose)
    monkeypatch.setattr(discovery, "read_selected_source_artifact", fake_read_artifact)
    monkeypatch.setattr(source, "_source_projects", fake_source_projects)
    monkeypatch.setattr(profiles, "prepare_applications", fake_prepare_apps)

    result = release.prepare_released_snapshots(
        checkout, commit, "example/repository", output, tmp_path / "uv", time.monotonic() + 60,
        components=("worktree-manager", "agent-worktrees", "agent-bridge"),
        extras={"agent-bridge": ("extra-a",)},
        main_head=main_head,
    )
    assert discover_calls == [commit]
    assert len(compose_calls) == 1
    assert compose_calls[0]["finalized_main"] is True
    assert compose_calls[0]["closed_wheel_source"] is True
    assert compose_calls[0]["main_head"] == main_head
    assert set(verified_components) == {"standalone-worktree-manager", "agent-worktrees", "agent-bridge"}
    assert batch_calls == [{"components": ["worktree-manager", "agent-worktrees", "agent-bridge"], "extras": {"agent-bridge": ["extra-a"]}}]
    record_written = json.loads((output / "inputs" / source.MANIFEST).read_text(encoding="utf-8"))
    for key in ("worktree-manager", "agent-worktrees", "agent-bridge"):
        proj = record_written["projects"][key]
        assert proj["input_mode"] == "closed-wheels"
        sa = proj["source_artifact"]
        assert sa["schema"] == "copilot-extensions.source-associated-wheel"
        assert sa["version"] == 1
        assert sa["source"] == proj["source"]
        assert sa["provenance"]["repository"] == "example/repository"
    assert result == {
        name: output / "profiles" / name / "snapshot"
        for name in ("worktree-manager", "agent-worktrees", "agent-bridge")
    }


@pytest.mark.parametrize("mode", ["snapshots", "footprint"])
@pytest.mark.parametrize("fault", ["absent", "tamper"])
def test_released_snapshots_cli_returns_3_only_on_typed_absence_and_fails_closed_on_tamper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    mode: str, fault: str,
) -> None:
    from artifact_source_build import PromotionArtifactError

    checkout = tmp_path / "checkout"
    checkout.mkdir()

    def fake_prepare_released(*_args: Any, **_kwargs: Any) -> dict[str, Path]:
        if fault == "absent":
            raise release.ReleaseInputsUnavailable("release not published")
        raise PromotionArtifactError("tampered bundle digest")

    monkeypatch.setattr(release, "prepare_released_snapshots", fake_prepare_released)
    argv = [
        "--checkout", str(checkout), "--commit", "a" * 40, "--main-head", "b" * 40,
        "--repository", "example/repository", "--output", str(tmp_path / "out"),
        "--uv", str(tmp_path / "uv"), "--github-command", json.dumps(["engine", "repos", "gh", "--"]),
        "--component", "worktree-manager",
        *(["--snapshots"] if mode == "snapshots" else []),
    ]
    if fault == "absent":
        assert release.main(argv) == 3
        assert "unavailable" in capsys.readouterr().err
    else:
        with pytest.raises(PromotionArtifactError, match="tampered"):
            release.main(argv)


@pytest.mark.parametrize("failure_mode", [
    "missing-gh-binary",
    "gh-not-on-path",
    "missing-configured-account",
    "refusing-ambient",
])
def test_github_runner_maps_pre_verification_access_failures_to_release_unavailable(
    monkeypatch: pytest.MonkeyPatch, failure_mode: str,
) -> None:
    def fake_run(command: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        if failure_mode == "missing-gh-binary":
            raise FileNotFoundError("gh")
        stderr = {
            "gh-not-on-path": "gh CLI not found on PATH\n",
            "missing-configured-account": "Repository-scoped GitHub access requires a configured account\n",
            "refusing-ambient": "refusing ambient authentication.\n",
        }[failure_mode]
        return subprocess.CompletedProcess(command, 1, "", stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = release._github_runner(["engine", "repos", "gh", "--require-account", "example/repo", "--"])
    with pytest.raises(release.ReleaseInputsUnavailable):
        runner(["api", "repos/example/repo/releases/tags/python-artifacts-" + "a" * 40])


def test_finalized_main_closed_wheel_compose_scopes_extraction_and_skips_sibling_lib_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Finalized Main with closed_wheel_source=True preserves Main ancestry checks,
    excludes unrelated repo trees (docs, efforts, other plugins), and produces a
    closed-wheels input_mode so profile preparation does not traverse sibling libs."""
    import install_source as source_inputs
    import installer_engine as engine

    monkeypatch.undo()
    repo = tmp_path / "repo"
    (repo / "plugins" / "demo" / "src" / "demo").mkdir(parents=True)
    (repo / "plugins" / "demo" / "src" / "demo" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (repo / "plugins" / "demo" / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0.0"\ndependencies = ["sib"]\n'
        '[tool.uv.sources]\nsib = { path = "../../libs/sib", editable = true }\n',
        encoding="utf-8",
    )
    (repo / "libs" / "sib" / "src" / "sib").mkdir(parents=True)
    (repo / "libs" / "sib" / "src" / "sib" / "__init__.py").write_text("Y = 2\n", encoding="utf-8")
    (repo / "libs" / "sib" / "pyproject.toml").write_text(
        '[project]\nname = "sib"\nversion = "1.0.0"\n', encoding="utf-8",
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "huge.md").write_text("unrelated docs\n", encoding="utf-8")
    (repo / "efforts").mkdir()
    (repo / "efforts" / "note.md").write_text("unrelated effort\n", encoding="utf-8")
    (repo / "plugins" / "other" / "src" / "other").mkdir(parents=True)
    (repo / "plugins" / "other" / "src" / "other" / "__init__.py").write_text("Z = 3\n", encoding="utf-8")
    (repo / "plugins" / "other" / "pyproject.toml").write_text(
        '[project]\nname = "other"\nversion = "1.0.0"\n', encoding="utf-8",
    )

    def git(*args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
        )
        return proc.stdout.strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    git("add", ".")
    git("commit", "-qm", "initial main")
    commit = git("rev-parse", "HEAD")

    out = tmp_path / "inputs"
    record = source.compose(
        repo, commit, commit, out, finalized_main=True,
        projects=("demo",), closed_wheel_source=True, deadline=time.monotonic() + 60,
    )
    assert record["kind"] == "main"
    assert record["main_head"] == commit
    extracted = out / "source"
    assert (extracted / "plugins" / "demo" / "src" / "demo" / "__init__.py").is_file()
    assert not (extracted / "docs" / "huge.md").exists()
    assert not (extracted / "efforts" / "note.md").exists()
    assert not (extracted / "plugins" / "other" / "src" / "other" / "__init__.py").exists()

    # Non-finalized composed Main still refuses closed_wheel_source=True.
    with pytest.raises(ValueError, match="uncomposed Git source"):
        source.compose(
            repo, commit, commit, tmp_path / "bad-composed", finalized_main=False,
            projects=("demo",), closed_wheel_source=True, deadline=time.monotonic() + 60,
        )

    # With input_mode=closed-wheels, package-root traversal stays strictly on demo,
    # never walking sibling library sources (libs/sib).
    _, _, payloads, identities = source._source_projects(extracted, record, ("demo",))
    src_doc = identities["demo"].document()
    record["projects"]["demo"] = {
        "payload": payloads["demo"].relative_to(out).as_posix(),
        "source": src_doc,
        "input_mode": "closed-wheels",
        "source_artifact": {
            "schema": "copilot-extensions.source-associated-wheel",
            "version": 1,
            "source": src_doc,
            "wheel": {"name": "demo", "version": "1.0.0", "filename": "demo-1.0.0-py3-none-any.whl", "sha256": "sha256:" + "0" * 64},
            "provenance": {"repository": "example/repo"},
        },
    }
    (out / source.MANIFEST).write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    selected = source_inputs.select_project(out, "demo")
    assert selected.closed_wheel_source is True
    assert engine._package_roots(selected.payload, closed_wheels=True) == (selected.payload,)
    assert len(engine._package_roots(selected.payload, closed_wheels=False)) == 2


def test_parallel_release_verification_prioritizes_verification_error_over_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When one parallel worker raises ReleaseInputsUnavailable before another fails
    verification, the non-absence verification error must win and prevent exit-3 fallback."""
    import threading
    from artifact_source_build import PromotionArtifactError

    commit, main_head = "a" * 40, "b" * 40
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    unavailable_finished = threading.Event()

    index = {
        "dev_head": "d" * 40,
        "artifacts": [
            {"plugin": "agent-worktrees", "version": "2.0.0", "filename": "aw.zip"},
            {"plugin": "agent-bridge", "version": "3.0.0", "filename": "ab.zip"},
        ],
    }

    def fake_compose(
        _repo: Path, src_commit: str, mh: str | None, inputs: Path, **_kwargs: Any,
    ) -> dict[str, Any]:
        (inputs / "source").mkdir(parents=True)
        return {
            "schema": "copilot-extensions.install-source", "version": 1,
            "kind": "main", "source_commit": src_commit, "source_tree": "c" * 40,
            "main_head": mh, "projects": {},
        }

    def fake_read_artifact(
        _release_dir: Path, *, component: str, **_kwargs: Any,
    ) -> tuple[dict[str, Any], str]:
        if component == "agent-worktrees":
            unavailable_finished.set()
            raise release.ReleaseInputsUnavailable("transient auth refusal")
        unavailable_finished.wait(timeout=5.0)
        raise PromotionArtifactError("tampered bundle attestation")

    monkeypatch.setattr(discovery, "discover_promoted_source", lambda *_a, **_k: (index, {}))
    monkeypatch.setattr(source, "compose", fake_compose)
    monkeypatch.setattr(discovery, "read_selected_source_artifact", fake_read_artifact)

    with pytest.raises(PromotionArtifactError, match="tampered bundle attestation"):
        release.main([
            "--checkout", str(checkout), "--commit", commit, "--main-head", main_head,
            "--repository", "example/repository", "--output", str(tmp_path / "out"),
            "--uv", str(tmp_path / "uv"), "--snapshots",
            "--component", "agent-worktrees", "--component", "agent-bridge",
        ])


def test_github_runner_mints_scoped_token_once_and_reuses_direct_gh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scoped ``--require-account`` runners resolve a repo token once via the wrapper
    and run direct ``gh`` for subsequent concurrent calls without ambient tokens."""
    from concurrent.futures import ThreadPoolExecutor
    import shutil

    seen: list[tuple[list[str], dict[str, str]]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-gh-tok")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "ambient-ghe-tok")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "ambient-ghe2-tok")
    monkeypatch.setenv("ARTIFACT_VERIFY_TOKEN", "ambient-verify-tok")
    monkeypatch.setenv("GH_HTTP_UNIX_SOCKET", "/tmp/evil.sock")
    monkeypatch.setenv("GH_REPO", "other/repo")
    monkeypatch.setenv("GH_DEBUG", "api")
    monkeypatch.setenv("GH_FORCE_TTY", "1")
    monkeypatch.setenv("AGENT_WORKTREES_IDENTITY_VAULT_SECRET", "vault-secret")

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append((list(cmd), dict(kwargs["env"])))
        if cmd[-2:] == ["auth", "token"]:
            return subprocess.CompletedProcess(cmd, 0, "ghp_scopedtoken123456\n", "")
        if cmd[-1] == "fail":
            return subprocess.CompletedProcess(cmd, 1, "", "leaked ghp_scopedtoken123456 here")
        return subprocess.CompletedProcess(cmd, 0, b"ok" if not kwargs["text"] else "ok", b"" if not kwargs["text"] else "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = release._github_runner(["engine", "repos", "gh", "--require-account", "example/repo", "--"])
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: runner(["api", f"item/{i}"]), range(6)))
    assert all(r.returncode == 0 and r.stdout == "ok" for r in results)
    auth_calls = [c for c, _e in seen if c[-2:] == ["auth", "token"]]
    direct_calls = [(c, e) for c, e in seen if c[0] == "/usr/bin/gh"]
    assert len(auth_calls) == 1
    assert len(direct_calls) == 6
    for _cmd, env in direct_calls:
        assert env["GH_TOKEN"] == "ghp_scopedtoken123456"
        assert env["GH_HOST"] == "github.com"
        assert env["GH_PROMPT_DISABLED"] == "1"
        assert env["GH_PAGER"] == "cat"
        for blocked in (
            "GITHUB_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GH_ENTERPRISE_TOKEN",
            "ARTIFACT_VERIFY_TOKEN", "GH_HTTP_UNIX_SOCKET", "GH_REPO",
            "GH_DEBUG", "GH_FORCE_TTY", "AGENT_WORKTREES_IDENTITY_VAULT_SECRET",
        ):
            assert blocked not in env
    err = runner(["api", "fail"])
    assert err.returncode == 1
    assert "ghp_scopedtoken123456" not in err.stderr
    assert "[redacted]" in err.stderr


def test_github_runner_falls_back_to_wrapper_when_token_probe_returns_non_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    seen: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[Any]:
        seen.append(list(cmd))
        if cmd[-2:] == ["auth", "token"]:
            return subprocess.CompletedProcess(cmd, 1, "", "unsupported subcommand")
        return subprocess.CompletedProcess(cmd, 0, "via-wrapper", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = release._github_runner(["engine", "repos", "gh", "--require-account", "example/repo", "--"])
    assert runner(["api", "one"]).stdout == "via-wrapper"
    assert runner(["api", "two"]).stdout == "via-wrapper"
    assert seen == [
        ["engine", "repos", "gh", "--require-account", "example/repo", "--", "auth", "token"],
        ["engine", "repos", "gh", "--require-account", "example/repo", "--", "api", "one"],
        ["engine", "repos", "gh", "--require-account", "example/repo", "--", "api", "two"],
    ]


def test_github_runner_retries_token_probe_once_after_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    seen: list[list[str]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    auth_attempts = 0

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[Any]:
        nonlocal auth_attempts
        seen.append(list(cmd))
        if cmd[-2:] == ["auth", "token"]:
            auth_attempts += 1
            if auth_attempts == 1:
                return subprocess.CompletedProcess(cmd, 1, "", "identity observation timeout")
            return subprocess.CompletedProcess(cmd, 0, "ghp_retriedtoken999\n", "")
        return subprocess.CompletedProcess(cmd, 0, "direct-ok", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    runner = release._github_runner(["engine", "repos", "gh", "--require-account", "example/repo", "--"])
    assert runner(["api", "one"]).stdout == "direct-ok"
    assert runner(["api", "two"]).stdout == "direct-ok"
    assert auth_attempts == 2
    assert seen[-2:] == [["/usr/bin/gh", "api", "one"], ["/usr/bin/gh", "api", "two"]]


def test_agent_worktrees_declares_callback_timeout_seconds() -> None:
    """agent-worktrees declares callback_timeout_seconds so install_timeout is not capped at 180s."""
    import local_install_profile as profiles
    import runtime_application_install as rai
    import runtime_application_project as rap

    meta = profiles.dependencies._toml(release.ROOT / "plugins/agent-worktrees/pyproject.toml")
    app = meta["tool"]["copilot-extensions"]["application"]
    setup, start = rap.install_callbacks("agent-worktrees", metadata=meta)
    assert setup == ["__source-setup"]
    assert start == ["__source-start"]
    assert app["callback_timeout_seconds"] == {"setup": 180, "start": 360}
    record = {"name": "agent-worktrees", "setup": setup, "start": start, "callback_timeout_seconds": app["callback_timeout_seconds"]}
    assert rai.application_install_timeout(record) > 180


def test_application_extras_rejects_unhashable_elements_with_parser_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        release.main([
            "--checkout", str(tmp_path), "--commit", "a" * 40,
            "--repository", "example/repository", "--output", str(tmp_path / "out"),
            "--component", "agent-containers",
            "--application-extras", '{"agent-containers":[{}]}',
        ])
    assert excinfo.value.code == 2
    assert "Invalid --application-extras entry" in capsys.readouterr().err

