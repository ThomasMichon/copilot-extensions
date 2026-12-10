"""Tests for tools/local_promoted_footprint.py (atomic local-promotion producer CLI)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

_TOOLS_DIR = Path(__file__).resolve().parent
_WM_SRC = _TOOLS_DIR.parent / "worktree-manager" / "src"
for _entry in (str(_TOOLS_DIR), str(_WM_SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import local_install_source
import local_promoted_footprint as producer
from worktree_manager import promoted_footprint

_CREATION_FLAGS: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, check=False, creationflags=_CREATION_FLAGS,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {result.stderr}")
    return result.stdout.strip()


def _commit(repo: Path, message: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.email=test@example.com", "-c", "user.name=Test", "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


def _write_app(repo: Path, app_name: str, version: str, *, code: str = "VALUE = 1\n") -> None:
    plugin_dir = repo / "plugins" / app_name
    pkg_dir = plugin_dir / "src" / app_name.replace("-", "_")
    pkg_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text(code, encoding="utf-8")
    (plugin_dir / "application-source.json").write_text(
        json.dumps(
            {"schema": "copilot-extensions.application-source", "version": 1, "name": app_name},
            sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    (plugin_dir / "pyproject.toml").write_text(
        f'[project]\nname = "{app_name}"\nversion = "{version}"\n'
        f'requires-python = ">=3.10"\n'
        f'[project.scripts]\n{app_name} = "{app_name.replace("-", "_")}:main"\n',
        encoding="utf-8",
    )


def _make_repo(tmp_path: Path, *, create_main: bool = True) -> tuple[Path, str, str]:
    repo = tmp_path / "source-repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-b", "main" if create_main else "dev")
    _write_app(repo, "demo-app", "0.1.0")
    _write_app(repo, "beta-app", "0.2.0")
    main_commit = _commit(repo, "Initial promoted main seed")
    if create_main:
        _git(repo, "checkout", "-b", "dev")
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 2\n")
    changefiles = repo / ".changefiles"
    changefiles.mkdir(exist_ok=True)
    (changefiles / "pending.json").write_text(
        json.dumps({"changes": [{"plugin": "demo-app", "type": "patch"}]}) + "\n",
        encoding="utf-8",
    )
    dev_commit = _commit(repo, "Dev change with pending changefile")
    return repo, main_commit, dev_commit


def _install_fake_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    *,
    calls: list[str] | None = None,
    corrupt_wheel_digest: bool = False,
    omit_published_app: str | None = None,
    build_delay: float = 0.0,
) -> None:
    def fake_compose(
        repository: Path,
        commit: str,
        main_head: str | None,
        output: Path,
        *,
        finalized_main: bool = False,
        deadline: float | None = None,
        source_descriptor: dict[str, Any] | None = None,
        projects: tuple[str, ...] | None = None,
        observer: Any = None,
        closed_wheel_source: bool = False,
        published_applications: bool = False,
    ) -> dict[str, Any]:
        assert not finalized_main
        assert published_applications is True
        assert main_head is not None
        if calls is not None:
            calls.append(f"compose:{commit}")
        if build_delay > 0:
            time.sleep(build_delay)
        source_tree = _git(repository, "rev-parse", f"{commit}^{{tree}}")
        output.mkdir(parents=True, mode=0o700)
        source_dir = output / "source"
        source_dir.mkdir(mode=0o700)
        for project in projects or ():
            component = project.removeprefix("standalone:")
            if component == omit_published_app:
                continue
            app_dir = source_dir / "apps" / component
            app_dir.mkdir(parents=True, mode=0o700)
            (app_dir / "pyproject.toml").write_text(
                f'[project]\nname = "{component}"\nversion = "0.1.0"\n',
                encoding="utf-8",
            )
            (app_dir / "runtime-source.json").write_text(
                json.dumps(
                    {
                        "plugin": component,
                        "package_version": "0.1.0",
                        "source_commit": commit,
                        "source_tree": source_tree,
                    },
                    sort_keys=True,
                ) + "\n",
                encoding="utf-8",
            )
        comp_tree = hashlib.sha1(f"{commit}:{main_head}".encode("utf-8")).hexdigest()
        return {
            "schema": "copilot-extensions.install-source",
            "version": 1,
            "kind": "source",
            "source_commit": commit,
            "source_tree": source_tree,
            "main_head": main_head,
            "composition": {"main_seed": main_head, "tree": comp_tree},
            "projects": {},
        }

    def fake_build_projects(
        output: Path,
        record: dict[str, Any],
        *,
        projects: tuple[str, ...] | None = None,
        source_policy: str = "governed",
        min_age_days: int | None = None,
        reuse_source: Path | None = None,
        uv: str | Path | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        if calls is not None:
            calls.append(f"build:{record['source_commit']}:{source_policy}")
        # Create a transient build-tools dir to verify promote_local strips it.
        build_tools = output / "build-tools"
        build_tools.mkdir(exist_ok=True)
        (build_tools / "marker.txt").write_text("transient\n", encoding="utf-8")

        built_projects: dict[str, Any] = {}
        for project in projects or ():
            component = project.removeprefix("standalone:")
            key = "worktree-manager" if project == "standalone:worktree-manager" else project
            wheel_dir = output / "wheels" / component
            wheel_dir.mkdir(parents=True, exist_ok=True)
            wheel_name = f"{component.replace('-', '_')}-0.1.0-py3-none-any.whl"
            wheel_bytes = f"wheel:{component}:{record['source_commit']}\n".encode("utf-8")
            (wheel_dir / wheel_name).write_bytes(wheel_bytes)
            sha = f"sha256:{hashlib.sha256(wheel_bytes).hexdigest()}"
            if corrupt_wheel_digest:
                sha = "sha256:" + ("0" * 64)
            built_projects[key] = {
                "payload": f"source/plugins/{component}",
                "wheels": f"wheels/{component}",
                "artifact": {
                    "version": "0.1.0",
                    "wheels": [{"filename": wheel_name, "sha256": sha}],
                },
            }
        record["projects"] = built_projects
        (output / "install-source.json").write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )
        return record

    monkeypatch.setattr(local_install_source, "compose", fake_compose)
    monkeypatch.setattr(local_install_source, "build_projects", fake_build_projects)


def test_promote_local_creates_validated_layout_and_cleans_build_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, main_commit, dev_commit = _make_repo(tmp_path)
    # Dirty uncommitted edits in the working tree must not mutate tracked files or leak.
    tracked_toml = repo / "plugins" / "demo-app" / "pyproject.toml"
    original_toml = tracked_toml.read_text(encoding="utf-8")
    (repo / "plugins" / "demo-app" / "uncommitted.txt").write_text("dirty\n", encoding="utf-8")

    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls)
    output = tmp_path / "promoted"

    result = producer.promote_local(
        repo, output, commit="dev", uv=Path("/fake/uv"),
    )

    assert result["action"] == "promoted"
    assert result["output"] == str(output)
    assert calls == [f"compose:{dev_commit}", f"build:{dev_commit}:governed"]

    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["kind"] == "local-promotion"
    manifest = validated["manifest"]
    assert manifest["source_commit"] == dev_commit
    assert manifest["source_tree"] == _git(repo, "rev-parse", f"{dev_commit}^{{tree}}")
    assert manifest["main_seed"] == main_commit
    assert manifest["apps"] == ["beta-app", "demo-app"]
    assert manifest["wheels_dir"] == "wheels"
    assert manifest["install_source"] == "install-source.json"
    assert manifest["applications"]["demo-app"]["app_dir"] == "apps/demo-app"
    assert manifest["applications"]["demo-app"]["wheels_dir"] == "wheels/demo-app"

    assert (output / "install-source.json").is_file()
    assert (output / "apps" / "demo-app" / "runtime-source.json").is_file()
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").is_file()
    assert not (output / "build-tools").exists()
    assert not (output / ".changefiles").exists()
    assert not (output / "source" / ".changefiles").exists()
    assert tracked_toml.read_text(encoding="utf-8") == original_toml


def test_promote_local_idempotent_noop_and_force_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls)
    output = tmp_path / "promoted"

    first = producer.promote_local(
        repo, output, commit=dev_commit, apps=("demo-app", "beta-app"), uv="/fake/uv",
    )
    assert first["action"] == "promoted"
    assert len(calls) == 2

    # Different app flag ordering resolves to the same canonical sorted roster -> unchanged.
    second = producer.promote_local(
        repo, output, commit=dev_commit, apps=("beta-app", "demo-app"), uv="/fake/uv",
    )
    assert second["action"] == "unchanged"
    assert len(calls) == 2

    forced = producer.promote_local(
        repo, output, commit=dev_commit, apps=("beta-app", "demo-app"), uv="/fake/uv", force=True,
    )
    assert forced["action"] == "promoted"
    assert len(calls) == 4


def test_promote_local_rebuilds_when_wheel_corrupted_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls)
    output = tmp_path / "promoted"

    producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert len(calls) == 2

    wheel = output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"corrupted")
    rebuilt = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert rebuilt["action"] == "promoted"
    assert len(calls) == 4
    assert wheel.read_bytes() == f"wheel:demo-app:{dev_commit}\n".encode("utf-8")


def test_promote_local_advancing_commit_atomically_replaces_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    assert first["manifest"]["source_commit"] == dev1

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 3\n")
    dev2 = _commit(repo, "Advance dev commit")

    second = producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")
    assert second["action"] == "promoted"
    assert second["manifest"]["source_commit"] == dev2
    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev2
    leftovers = [
        p.name for p in output.parent.iterdir()
        if ".staging-" in p.name or ".previous-" in p.name
    ]
    assert leftovers == []


def test_promote_local_rolls_back_previous_output_on_swap_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 4\n")
    dev2 = _commit(repo, "Second commit whose swap fails")

    monkeypatch.setattr(producer, "_try_linux_exchange", lambda _staged, _output: False)
    real_rename = producer._rename_directory
    rename_calls = 0

    def fail_on_staged_swap(source: Path, destination: Path, *, deadline: float | None) -> None:
        nonlocal rename_calls
        rename_calls += 1
        if rename_calls == 2:
            raise OSError("simulated swap failure")
        real_rename(source, destination, deadline=deadline)

    monkeypatch.setattr(producer, "_rename_directory", fail_on_staged_swap)

    with pytest.raises(OSError, match="simulated swap failure"):
        producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")

    # Previous valid promoted footprint must be restored intact and staging cleaned up.
    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev1
    assert not any(".staging-" in p.name or ".previous-" in p.name for p in output.parent.iterdir())


def test_promote_local_preserves_existing_output_on_validation_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 5\n")
    dev2 = _commit(repo, "Commit with bad wheel digest")
    _install_fake_pipeline(monkeypatch, corrupt_wheel_digest=True)

    with pytest.raises(producer.LocalPromotionError, match="digest mismatch"):
        producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")

    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev1
    assert not any(".staging-" in p.name for p in output.parent.iterdir())


def test_promote_local_refuses_unsafe_targets_and_invalid_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)

    # Inside checkout
    with pytest.raises(producer.LocalPromotionError, match="outside --source-checkout"):
        producer.promote_local(repo, repo / "promoted", commit=dev_commit, uv="/fake/uv")

    # Enclosing checkout
    with pytest.raises(producer.LocalPromotionError, match="outside --source-checkout"):
        producer.promote_local(repo, repo.parent, commit=dev_commit, uv="/fake/uv")

    # Non-empty unrelated directory
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "important.txt").write_text("do not delete\n", encoding="utf-8")
    with pytest.raises(producer.LocalPromotionError, match="unrelated directory"):
        producer.promote_local(repo, unrelated, commit=dev_commit, uv="/fake/uv")
    assert (unrelated / "important.txt").is_file()

    # Symlink output
    real_dir = tmp_path / "real-dir"
    real_dir.mkdir()
    symlink_output = tmp_path / "linked-output"
    try:
        symlink_output.symlink_to(real_dir, target_is_directory=True)
    except OSError:
        pass
    else:
        with pytest.raises(producer.LocalPromotionError, match="links"):
            producer.promote_local(repo, symlink_output, commit=dev_commit, uv="/fake/uv")

    # Unknown and duplicate --app
    with pytest.raises(producer.LocalPromotionError, match="declares no application"):
        producer.promote_local(repo, tmp_path / "out1", commit=dev_commit, apps=("no-such-app",), uv="/fake/uv")
    with pytest.raises(producer.LocalPromotionError, match="Duplicate --app"):
        producer.promote_local(
            repo, tmp_path / "out2", commit=dev_commit, apps=("demo-app", "demo-app"), uv="/fake/uv",
        )

    # Invalid min_age_days with governed policy
    with pytest.raises(producer.LocalPromotionError, match="seasoned-public"):
        producer.promote_local(
            repo, tmp_path / "out3", commit=dev_commit, source_policy="governed", min_age_days=7, uv="/fake/uv",
        )

    # Missing main seed when no main branch exists
    no_main_repo, _, no_main_dev = _make_repo(tmp_path / "no-main", create_main=False)
    with pytest.raises(producer.LocalPromotionError, match="Cannot resolve --main-seed"):
        producer.promote_local(no_main_repo, tmp_path / "out4", commit=no_main_dev, uv="/fake/uv")


def test_discover_commit_roster_reads_commit_only_ignores_dirty_worktree(tmp_path: Path) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    # Add an uncommitted app in the working tree; commit-only discovery must ignore it.
    _write_app(repo, "uncommitted-app", "9.9.9")

    selected, closure, sources = producer.discover_commit_roster(
        repo, dev_commit, None, deadline=time.monotonic() + 60,
    )
    assert selected == ("beta-app", "demo-app")
    assert set(closure) == {"beta-app", "demo-app"}
    assert "uncommitted-app" not in sources


def test_promote_local_concurrent_lock_serializes_same_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls, build_delay=0.15)
    output = tmp_path / "shared-promoted"
    barrier = threading.Barrier(2)

    def run_once() -> dict[str, Any]:
        barrier.wait(timeout=10)
        return producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run_once) for _ in range(2)]
        results = [future.result(timeout=30) for future in futures]

    actions = sorted(item["action"] for item in results)
    assert actions == ["promoted", "unchanged"]
    assert len(calls) == 2
    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev_commit


def test_cli_main_emits_clean_json_and_handles_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "cli-promoted"

    rc = producer.main([
        "--source-checkout", str(repo),
        "--output", str(output),
        "--commit", dev_commit,
        "--app", "demo-app",
        "--uv", "/fake/uv",
    ])
    captured = capsys.readouterr()
    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["action"] == "promoted"
    assert payload["manifest"]["apps"] == ["demo-app"]

    rc_err = producer.main([
        "--source-checkout", str(repo),
        "--output", str(output),
        "--commit", dev_commit,
        "--app", "nonexistent-app",
        "--uv", "/fake/uv",
    ])
    err_captured = capsys.readouterr()
    assert rc_err == 1
    assert "nonexistent-app" in err_captured.err
