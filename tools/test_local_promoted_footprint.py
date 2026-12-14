"""Tests for tools/local_promoted_footprint.py (atomic local-promotion producer CLI)."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

_TOOLS_DIR = Path(__file__).resolve().parent
_WM_SRC = _TOOLS_DIR.parent / "worktree-manager" / "src"
for _entry in (str(_TOOLS_DIR), str(_WM_SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import _local_promoted_footprint_fs as producer_fs
import local_install_source
import local_promoted_footprint as producer
import published_application
from source_preparation_process import procutil_module
from worktree_manager import promoted_footprint

_CREATION_FLAGS: int = int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if sys.platform == "win32" else 0


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


def _git(repo: Path, *args: str) -> str:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, env=env, check=False, creationflags=_CREATION_FLAGS,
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


def _bind_canonical_identity(
    directory: Path, *, plugin: str, version: str, commit: str, tree: str,
) -> dict[str, Any]:
    owner, fingerprints = published_application._identity_owner()
    digest = owner.assembly_hash(
        directory,
        native_path=fingerprints.native_path,
        fingerprint=fingerprints.fingerprint_source,
    )
    identity = owner.SourceIdentity(
        plugin,
        version,
        commit,
        tree,
        digest,
        owner.runtime_version(version, commit, digest),
    )
    document: dict[str, Any] = identity.document()
    (directory / "runtime-source.json").write_text(
        json.dumps(document, sort_keys=True) + "\n", encoding="utf-8",
    )
    return document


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
            for relative_dir in (Path("apps") / component, Path("plugins") / component):
                app_dir = source_dir / relative_dir
                pkg_dir = app_dir / "src" / component.replace("-", "_")
                pkg_dir.mkdir(parents=True, mode=0o700)
                (pkg_dir / "__init__.py").write_text(
                    f'COMMIT = "{commit}"\n', encoding="utf-8",
                )
                (app_dir / "pyproject.toml").write_text(
                    f'[project]\nname = "{component}"\nversion = "0.1.0"\n',
                    encoding="utf-8",
                )
                _bind_canonical_identity(
                    app_dir, plugin=component, version="0.1.0", commit=commit, tree=source_tree,
                )
        comp_tree = source_tree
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
            payload_dir = output / "source" / "plugins" / component
            source_doc = json.loads((payload_dir / "runtime-source.json").read_text(encoding="utf-8"))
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
                "source": source_doc,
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
    assert "generation_dir" not in manifest
    assert "generation_root" not in validated
    assert promoted_footprint.promoted_generation_root(output, validated) == output
    assert manifest["source_commit"] == dev_commit
    assert manifest["source_tree"] == _git(repo, "rev-parse", f"{dev_commit}^{{tree}}")
    assert manifest["main_seed"] == main_commit
    assert manifest["apps"] == ["beta-app", "demo-app"]
    assert manifest["wheels_dir"] == "wheels"
    assert manifest["install_source"] == "install-source.json"
    assert manifest["source_dir"] == "source"
    assert manifest["applications"]["demo-app"]["app_dir"] == "apps/demo-app"
    assert manifest["applications"]["demo-app"]["wheels_dir"] == "wheels/demo-app"

    assert (output / "install-source.json").is_file()
    assert (output / "apps" / "demo-app" / "runtime-source.json").is_file()
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").is_file()
    assert not (output / "generations").exists()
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
    assert "generation_dir" not in forced["manifest"]
    assert Path(forced["previous_backup"]).is_dir()


def test_promote_local_rebuilds_when_wheel_or_payload_damaged_or_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    assert len(calls) == 2

    # 1. Corrupting a wheel invalidates reuse and triggers repair in constant target.
    wheel = output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl"
    wheel.write_bytes(b"corrupted")
    rebuilt = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert rebuilt["action"] == "promoted"
    assert len(calls) == 4
    assert wheel.read_bytes() == f"wheel:demo-app:{dev_commit}\n".encode("utf-8")

    # 2. Modifying a file inside apps/<app>/ invalidates reuse via assembly-digest check.
    app_init = output / "apps" / "demo-app" / "src" / "demo_app" / "__init__.py"
    app_init.write_text('COMMIT = "tampered"\n', encoding="utf-8")
    repaired_app = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert repaired_app["action"] == "promoted"
    assert len(calls) == 6
    assert app_init.read_text(encoding="utf-8") == f'COMMIT = "{dev_commit}"\n'

    # 3. Deleting source/ (or a project payload under source/) invalidates reuse and repairs.
    shutil.rmtree(output / "source")
    repaired_source = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert repaired_source["action"] == "promoted"
    assert len(calls) == 8
    assert (output / "source" / "plugins" / "demo-app" / "src" / "demo_app" / "__init__.py").is_file()


def test_promote_local_constant_target_backup_restore_and_legacy_generation_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    assert first["manifest"]["source_commit"] == dev1
    assert "previous_backup" not in first

    # Simulate a legacy generation directory lingering from an earlier generation-backed layout.
    legacy_gen_name = "legacy-old-1234"
    legacy_gen_dir = output / "generations" / legacy_gen_name
    legacy_gen_dir.mkdir(parents=True)
    (legacy_gen_dir / "marker.txt").write_text("legacy\n", encoding="utf-8")

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 3\n")
    dev2 = _commit(repo, "Advance dev commit")

    second = producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")
    assert second["action"] == "promoted"
    assert second["manifest"]["source_commit"] == dev2
    backup_v1 = Path(second["previous_backup"])
    assert backup_v1.is_dir()
    assert promoted_footprint.validate_promoted_directory(backup_v1)["manifest"]["source_commit"] == dev1

    # Active constant target serves dev2, while legacy generation stays during its grace window.
    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev2
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").read_bytes() == (
        f"wheel:demo-app:{dev2}\n".encode("utf-8")
    )
    retired_marker = output / "generations" / f".{legacy_gen_name}.retired"
    assert retired_marker.is_file()

    # Restoring from a damaged backup (corrupted wheel) fails closed BEFORE modifying live target.
    corrupt_backup = tmp_path / "corrupt-backup"
    shutil.copytree(backup_v1, corrupt_backup)
    (corrupt_backup / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").write_bytes(b"corrupt")
    with pytest.raises(producer.LocalPromotionError, match="digest mismatch"):
        producer.restore_local(output, corrupt_backup)
    assert promoted_footprint.validate_promoted_directory(output)["manifest"]["source_commit"] == dev2

    # Restoring from backup_v1 transactionally reverts the constant target back to dev1.
    restored = producer.restore_local(output, backup_v1)
    assert restored["action"] == "restored"
    assert promoted_footprint.validate_promoted_directory(output)["manifest"]["source_commit"] == dev1
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").read_bytes() == (
        f"wheel:demo-app:{dev1}\n".encode("utf-8")
    )

    # Once legacy generation's grace window expires, a subsequent promotion prunes it and removes generations/.
    retired_marker.write_text(f"{time.time() - 7200.0:.6f}\n", encoding="utf-8")
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 30\n")
    dev3 = _commit(repo, "Third dev commit")
    third = producer.promote_local(repo, output, commit=dev3, apps=("demo-app",), uv="/fake/uv")
    assert third["action"] == "promoted"
    assert not (output / "generations").exists()


def test_promote_local_preexisting_empty_output_remains_retryable_after_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    output = tmp_path / "preexisting-empty"
    output.mkdir()

    _install_fake_pipeline(monkeypatch, corrupt_wheel_digest=True)
    with pytest.raises(producer.LocalPromotionError, match="digest mismatch"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    # Caller's directory is preserved and left empty (no leftover generations/ container).
    assert output.is_dir()
    assert list(output.iterdir()) == []

    # Subsequent retry succeeds without --force.
    _install_fake_pipeline(monkeypatch, corrupt_wheel_digest=False)
    retried = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert retried["action"] == "promoted"
    assert promoted_footprint.validate_promoted_directory(output)["manifest"]["source_commit"] == dev_commit


def test_promote_local_rebuilds_when_closure_project_and_artifacts_deleted(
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

    # Remove beta-app from install-source.json and delete its payload + wheels while keeping apps/beta-app.
    install_source_path = output / "install-source.json"
    record = json.loads(install_source_path.read_text(encoding="utf-8"))
    del record["projects"]["beta-app"]
    install_source_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    shutil.rmtree(output / "source" / "plugins" / "beta-app")
    shutil.rmtree(output / "wheels" / "beta-app")
    assert (output / "apps" / "beta-app").is_dir()

    repaired = producer.promote_local(
        repo, output, commit=dev_commit, apps=("demo-app", "beta-app"), uv="/fake/uv",
    )
    assert repaired["action"] == "promoted"
    assert len(calls) == 4
    new_record = json.loads((output / "install-source.json").read_text(encoding="utf-8"))
    assert set(new_record["projects"]) == {"beta-app", "demo-app"}
    assert (output / "wheels" / "beta-app" / "beta_app-0.1.0-py3-none-any.whl").is_file()


def test_promote_local_rebuilds_when_marketplace_metadata_is_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, _dev_commit = _make_repo(tmp_path)
    (repo / ".github" / "plugin").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "plugin" / "marketplace.json").write_text(
        json.dumps({"name": "copilot-extensions", "plugins": [{"name": "efforts", "source": "./plugins/efforts"}]}),
        encoding="utf-8",
    )
    (repo / "plugins" / "efforts").mkdir(parents=True, exist_ok=True)
    (repo / "plugins" / "efforts" / "plugin.json").write_text(
        json.dumps({"name": "efforts", "runtimeScope": "none"}), encoding="utf-8",
    )
    dev_commit = _commit(repo, "Add marketplace and payload-only plugin manifest")

    calls: list[str] = []
    _install_fake_pipeline(monkeypatch, calls=calls)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    assert (output / "marketplace" / "plugins" / "efforts" / "plugin.json").is_file()

    # Complete marketplace passes reuse validation.
    unchanged = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert unchanged["action"] == "unchanged"

    # Removing an exported payload-only plugin manifest invalidates reuse and repairs constant target.
    (output / "marketplace" / "plugins" / "efforts" / "plugin.json").unlink()
    rebuilt = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert rebuilt["action"] == "promoted"
    assert (output / "marketplace" / "plugins" / "efforts" / "plugin.json").is_file()


def test_promote_local_reader_lease_blocks_mirror_until_released(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 41\n")
    dev2 = _commit(repo, "Second commit while reader holds shared footprint lease")

    started_mirror = threading.Event()
    finished_mirror = threading.Event()
    mirror_result: dict[str, Any] = {}

    def run_promote() -> None:
        started_mirror.set()
        mirror_result.update(
            producer.promote_local(
                repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
            )
        )
        finished_mirror.set()

    with producer.hold_footprint_lease(output, exclusive=False) as leased_root:
        # Nested shared leases (parent + child process pattern) succeed without deadlocking.
        with producer.hold_footprint_lease(output, exclusive=False):
            worker = threading.Thread(target=run_promote, daemon=True)
            worker.start()
            assert started_mirror.wait(timeout=5.0)
            time.sleep(0.25)
            # Producer must wait until shared readers finish; active tree remains consistently dev1!
            assert not finished_mirror.is_set()
            assert promoted_footprint.validate_promoted_directory(leased_root)["manifest"]["source_commit"] == dev1
            assert (leased_root / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").read_bytes() == (
                f"wheel:demo-app:{dev1}\n".encode("utf-8")
            )

    worker.join(timeout=15.0)
    assert finished_mirror.is_set()
    assert mirror_result["action"] == "promoted"
    assert promoted_footprint.validate_promoted_directory(output)["manifest"]["source_commit"] == dev2


def test_promote_local_recovers_after_abruptly_interrupted_first_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)

    # Interrupted first build left our ownership breadcrumb, generations/, and a sibling temp selector.
    interrupted = tmp_path / "interrupted-first"
    (interrupted / "generations" / "abandoned-gen").mkdir(parents=True)
    producer_fs.write_owner_marker(interrupted)
    stray_tmp = producer_fs.write_selector_temp(interrupted, {"schema": "interrupted"})
    assert stray_tmp.parent == interrupted.parent

    recovered = producer.promote_local(repo, interrupted, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert recovered["action"] == "promoted"
    assert not (interrupted / producer_fs.OWNER_MARKER_NAME).exists()
    assert promoted_footprint.validate_promoted_directory(interrupted)["manifest"]["source_commit"] == dev_commit

    # A directory with generations/ but NO ownership breadcrumb remains refused as unrelated.
    unowned = tmp_path / "unowned-generations"
    (unowned / "generations").mkdir(parents=True)
    with pytest.raises(producer.LocalPromotionError, match="unrelated directory"):
        producer.promote_local(repo, unowned, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")


def test_promote_local_retains_published_generation_if_interrupted_after_selector_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    real_replace = producer_fs.replace_selector

    def replace_then_interrupt(source: Path, destination: Path) -> None:
        real_replace(source, destination)
        raise KeyboardInterrupt("delivered right after selector rename")

    monkeypatch.setattr(producer, "_replace_selector", replace_then_interrupt)

    # Case 1: Newly created output must NOT be deleted after selector rename already took effect.
    fresh_output = tmp_path / "fresh-interrupted"
    with pytest.raises(KeyboardInterrupt):
        producer.promote_local(repo, fresh_output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    validated_fresh = promoted_footprint.validate_promoted_directory(fresh_output)
    assert validated_fresh["manifest"]["source_commit"] == dev1

    # Case 2: Updating an existing output must NOT delete the newly live generation.
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 99\n")
    dev2 = _commit(repo, "Second commit interrupted after selector rename")
    with pytest.raises(KeyboardInterrupt):
        producer.promote_local(repo, fresh_output, commit=dev2, apps=("demo-app",), uv="/fake/uv")
    validated_updated = promoted_footprint.validate_promoted_directory(fresh_output)
    assert validated_updated["manifest"]["source_commit"] == dev2


def test_promote_local_retains_staging_on_owned_cleanup_error_and_protects_across_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    owned_cleanup_error = procutil_module("owned_process").OwnedCleanupError
    output = tmp_path / "promoted"
    observed_staged: list[Path] = []

    def unsettled_compose(
        repository: Path, commit: str, main_head: str | None, staged_out: Path, **_kwargs: Any,
    ) -> dict[str, Any]:
        staged_out.mkdir(parents=True, mode=0o700)
        (staged_out / "source.tar").write_bytes(b"in-flight-archive")
        observed_staged.append(staged_out)
        raise owned_cleanup_error("git child still writing")

    monkeypatch.setattr(local_install_source, "compose", unsettled_compose)
    with pytest.raises(owned_cleanup_error, match="native child cleanup"):
        producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")

    assert len(observed_staged) == 1
    retained = observed_staged[0]
    assert retained.is_dir()
    assert (retained / "source.tar").read_bytes() == b"in-flight-archive"
    assert not output.exists()

    # A subsequent retry must succeed WITHOUT deleting the earlier retained staging directory.
    _install_fake_pipeline(monkeypatch)
    retried = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert retried["action"] == "promoted"
    assert retained.is_dir()
    assert (retained / "source.tar").read_bytes() == b"in-flight-archive"


def test_promote_local_strips_posix_setuptools_residue_in_source_but_keeps_apps_strict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    base_build = local_install_source.build_projects

    def residue_build(output: Path, record: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        result = base_build(output, record, **kwargs)
        payload = output / "source" / "plugins" / "demo-app"
        (payload / "build" / "lib").mkdir(parents=True)
        (payload / "build" / "lib" / "artifact.py").write_text("# residue\n", encoding="utf-8")
        (payload / "demo_app.egg-info").mkdir()
        (payload / "demo_app.egg-info" / "PKG-INFO").write_text("Name: demo-app\n", encoding="utf-8")
        (payload / "src" / "demo_app" / "__pycache__").mkdir()
        (payload / "src" / "demo_app" / "__pycache__" / "__init__.cpython-312.pyc").write_bytes(b"pyc")
        return result

    monkeypatch.setattr(local_install_source, "build_projects", residue_build)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    retained_payload = output / "source" / "plugins" / "demo-app"
    assert not (retained_payload / "build").exists()
    assert not (retained_payload / "demo_app.egg-info").exists()
    assert not (retained_payload / "src" / "demo_app" / "__pycache__").exists()

    # Immediate re-run reuses the clean footprint without rebuilding.
    second = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert second["action"] == "unchanged"

    # Residue inside copied apps/<app>/ remains strictly rejected (triggers repair).
    (output / "apps" / "demo-app" / "demo_app.egg-info").mkdir()
    repaired = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert repaired["action"] == "promoted"


def test_retired_timestamp_refuses_symlink_and_repairs_empty_ordinary_marker(tmp_path: Path) -> None:
    empty_marker = tmp_path / ".gen-empty.retired"
    empty_marker.write_text("", encoding="utf-8")
    first_now = 1700000000.0
    assert producer_fs._retired_timestamp(empty_marker, now=first_now) == first_now
    assert producer_fs._retired_timestamp(empty_marker, now=first_now + 5000.0) == first_now

    outside_target = tmp_path / "outside-sentinel.txt"
    outside_target.write_text("do-not-truncate\n", encoding="utf-8")
    marker = tmp_path / ".gen-1.retired"
    try:
        marker.symlink_to(outside_target)
    except OSError:
        pytest.skip("symlinks unavailable on this platform")
    now = 1700000000.0
    observed = producer_fs._retired_timestamp(marker, now=now)
    assert observed == now
    assert outside_target.read_text(encoding="utf-8") == "do-not-truncate\n"


def test_promote_local_preserves_live_output_when_selector_replace_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 4\n")
    dev2 = _commit(repo, "Second commit whose selector flip fails")

    def fail_selector(_source: Path, _destination: Path) -> None:
        assert output.is_dir()
        assert (output / "promoted-footprint.json").is_file()
        raise OSError("simulated selector failure")

    # Verify exclusive rw lease stays held throughout rollback (shared readers cannot observe mid-rollback).
    import _local_promoted_footprint_publish as publish_fp

    real_rollback = publish_fp.ConstantTargetTransaction.rollback
    reader_blocked_during_rollback: list[bool] = []

    def spy_rollback(self: publish_fp.ConstantTargetTransaction) -> None:
        try:
            with producer_fs.hold_footprint_lease(output, exclusive=False, deadline=time.monotonic() + 0.05):
                reader_blocked_during_rollback.append(False)
        except Exception:
            reader_blocked_during_rollback.append(True)
        real_rollback(self)

    monkeypatch.setattr(publish_fp.ConstantTargetTransaction, "rollback", spy_rollback)
    monkeypatch.setattr(producer, "_replace_selector", fail_selector)

    with pytest.raises(OSError, match="simulated selector failure"):
        producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")

    assert reader_blocked_during_rollback == [True]
    # Output was rolled back cleanly; previous promoted footprint & wheels remain live.
    validated = promoted_footprint.validate_promoted_directory(output)
    assert validated["manifest"]["source_commit"] == dev1
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").read_bytes() == (
        f"wheel:demo-app:{dev1}\n".encode("utf-8")
    )
    assert not any(p.name.endswith(".tmp") for p in output.iterdir())


def test_exchange_backup_move_failure_still_rolls_back_exchanged_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import _local_promoted_footprint_publish as publish_fp
    import _local_promoted_marketplace_publish as mp_publish

    target = tmp_path / "target"
    staged = tmp_path / "staged"
    for root, label in ((target, "old"), (staged, "new")):
        for d in ("apps", "wheels", "source"):
            (root / d).mkdir(parents=True)
            (root / d / "marker.txt").write_text(label, encoding="utf-8")
        (root / "install-source.json").write_text(f'{{"label":"{label}"}}\n', encoding="utf-8")
        (root / "promoted-footprint.json").write_text(f'{{"label":"{label}"}}\n', encoding="utf-8")

    # Simulate an atomic exchange (swapping contents of src_dir and dst_dir) followed by rename failure.
    def fake_exchange(first: Path, second: Path) -> bool:
        tmp = tmp_path / f".swap-{first.name}"
        os.rename(first, tmp)
        os.rename(second, first)
        os.rename(tmp, second)
        return True

    def fail_backup_move(src: Path, dst: Path, *, deadline: float | None = None) -> None:
        raise OSError("simulated backup rename failure")

    monkeypatch.setattr(mp_publish, "_exchange_directories", fake_exchange)
    monkeypatch.setattr(producer_fs, "rename_directory", fail_backup_move)

    with pytest.raises(OSError, match="simulated backup rename failure"):
        publish_fp.begin_constant_target_mirror(
            target, staged, has_marketplace=False, deadline=time.monotonic() + 30.0,
        )

    # Even though moving the exchanged-out old tree failed, rollback restored "old" back into target!
    assert (target / "apps" / "marker.txt").read_text(encoding="utf-8") == "old"
    assert (target / "wheels" / "marker.txt").read_text(encoding="utf-8") == "old"
    assert (target / "source" / "marker.txt").read_text(encoding="utf-8") == "old"


def test_combined_exchange_move_and_rollback_failure_retains_staging_and_in_progress_marker_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import _local_promoted_marketplace_publish as mp_publish

    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert not (output / producer_fs.IN_PROGRESS_MARKER_NAME).exists()

    # Simulated SIGKILL mid-mirror leaves .local-promotion-in-progress.json -> readers fail closed,
    # and the next promote_local recovers and removes the marker.
    (output / producer_fs.IN_PROGRESS_MARKER_NAME).write_text('{"nonce":"crash"}\n', encoding="utf-8")
    with pytest.raises(promoted_footprint.PromotedFootprintError, match="interrupted mid-mirror"):
        promoted_footprint.validate_promoted_directory(output)
    repaired = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert repaired["action"] == "promoted"
    assert not (output / producer_fs.IN_PROGRESS_MARKER_NAME).exists()

    # Combined failure: exchange succeeds, moving old tree fails, AND rollback also fails ->
    # promote_local's finalizer MUST retain staged rather than deleting the only recovery copy.
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 77\n")
    dev2 = _commit(repo, "Dev2 for double-failure retention test")
    exchanged_once = False

    def fake_exchange(first: Path, second: Path) -> bool:
        nonlocal exchanged_once
        if exchanged_once:
            raise OSError("simulated rollback exchange failure")
        exchanged_once = True
        tmp = tmp_path / f".swap-{first.name}"
        os.rename(first, tmp)
        os.rename(second, first)
        os.rename(tmp, second)
        return True

    def fail_sync(src: Path, dst: Path, *, deadline: float) -> None:
        raise OSError("simulated rollback sync failure")

    def fail_move(src: Path, dst: Path, *, deadline: float | None = None) -> None:
        raise OSError("simulated backup rename failure")

    monkeypatch.setattr(mp_publish, "_exchange_directories", fake_exchange)
    monkeypatch.setattr(mp_publish, "_sync_directory_in_place", fail_sync)
    monkeypatch.setattr(producer_fs, "rename_directory", fail_move)

    with pytest.raises(OSError, match="simulated backup rename failure"):
        producer.promote_local(repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv")

    retained_stages = [p for p in output.parent.iterdir() if p.name.startswith(f".{output.name}.staging-")]
    assert len(retained_stages) == 1, f"expected retained staging recovery copy, found {retained_stages}"
    assert (retained_stages[0] / "apps" / "demo-app" / "runtime-source.json").is_file()
    assert (output / producer_fs.IN_PROGRESS_MARKER_NAME).is_file()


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
    assert (output / "wheels" / "demo-app" / "demo_app-0.1.0-py3-none-any.whl").read_bytes() == (
        f"wheel:demo-app:{dev1}\n".encode("utf-8")
    )


def test_windows_lock_waits_without_initializing_empty_lockfile(tmp_path: Path) -> None:
    lock_path = tmp_path / ".promoted.promote.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    attempts = 0
    seen_offsets: list[int] = []

    def fake_locking(target_fd: int, mode: int, nbytes: int) -> None:
        nonlocal attempts
        assert target_fd == fd
        assert nbytes == 1
        seen_offsets.append(os.lseek(target_fd, 0, os.SEEK_CUR))
        if mode == 2:
            attempts += 1
            if attempts == 1:
                raise PermissionError(errno.EACCES, "already locked by peer")

    fake_msvcrt = SimpleNamespace(LK_NBLCK=2, LK_UNLCK=0, locking=fake_locking)
    try:
        producer_fs.lock_windows_fd(fd, msvcrt_mod=fake_msvcrt, deadline=time.monotonic() + 10.0)
        producer_fs.unlock_windows_fd(fd, msvcrt_mod=fake_msvcrt)
        assert os.fstat(fd).st_size == 0
    finally:
        os.close(fd)

    assert attempts == 2
    assert seen_offsets == [producer_fs.WIN_LOCK_OFFSET] * 3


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

    # Group/world-writable pre-existing --output and generations/ are refused before reuse or publish.
    if sys.platform != "win32":
        writable_out = tmp_path / "writable-out"
        writable_out.mkdir()
        writable_out.chmod(0o777)
        try:
            with pytest.raises(producer.LocalPromotionError, match="ownership/permission"):
                producer.promote_local(repo, writable_out, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
        finally:
            writable_out.chmod(0o700)

        trusted_out = tmp_path / "trusted-then-writable-gen"
        producer.promote_local(repo, trusted_out, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
        gen_dir = trusted_out / "generations"
        gen_dir.mkdir(exist_ok=True)
        gen_dir.chmod(0o777)
        try:
            with pytest.raises(producer.LocalPromotionError, match="ownership/permission"):
                producer.promote_local(repo, trusted_out, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
        finally:
            gen_dir.chmod(0o700)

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


def test_cli_main_settles_or_retains_owned_cleanup_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    owned_cleanup_error = procutil_module("owned_process").OwnedCleanupError
    retained_before = len(producer._RETAINED_CLEANUP)
    deadlines: list[float] = []

    # Case 1: Wrapped OwnedCleanupError settles via retry_cleanup -> clean exit 1, nothing retained.
    def raise_settleable(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        cause = owned_cleanup_error(None, cleanup_retry=deadlines.append)
        raise RuntimeError("compose wrapper failure") from cause

    monkeypatch.setattr(producer, "promote_local", raise_settleable)
    rc_settled = producer.main([
        "--source-checkout", str(repo),
        "--output", str(tmp_path / "cli-settled"),
        "--commit", dev_commit,
        "--uv", "/fake/uv",
    ])
    assert rc_settled == 1
    assert len(deadlines) == 1
    assert deadlines[0] > time.monotonic() - 5.0
    assert len(producer._RETAINED_CLEANUP) == retained_before
    capsys.readouterr()

    # Case 2: Unsettled OwnedCleanupError stays retained and propagates rather than dropping custody.
    unsettled_attempts: list[float] = []

    def fail_retry(deadline: float) -> None:
        unsettled_attempts.append(deadline)
        raise OSError("still busy")

    unsettled_error = owned_cleanup_error(None, cleanup_retry=fail_retry)

    def raise_unsettled(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("unsettled wrapper") from unsettled_error

    monkeypatch.setattr(producer, "promote_local", raise_unsettled)
    try:
        with pytest.raises(RuntimeError, match="unsettled wrapper") as exc_info:
            producer.main([
                "--source-checkout", str(repo),
                "--output", str(tmp_path / "cli-unsettled"),
                "--commit", dev_commit,
                "--uv", "/fake/uv",
            ])
        assert exc_info.value.__cause__ is unsettled_error
        assert len(unsettled_attempts) == 1
        assert unsettled_error in producer._RETAINED_CLEANUP
    finally:
        if unsettled_error in producer._RETAINED_CLEANUP:
            producer._RETAINED_CLEANUP.remove(unsettled_error)
