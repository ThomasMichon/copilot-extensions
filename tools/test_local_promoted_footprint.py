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
from typing import Any, cast

import pytest

_TOOLS_DIR = Path(__file__).resolve().parent
_WM_SRC = _TOOLS_DIR.parent / "worktree-manager" / "src"
for _entry in (str(_TOOLS_DIR), str(_WM_SRC)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import _local_promoted_footprint_fs as producer_fs
import _local_promoted_footprint_linux as producer_linux
import _local_promoted_footprint_liveness as producer_liveness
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


def test_promote_local_repairs_missing_marketplace_file_without_an_existing_backup(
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
    assert "previous_backup" not in first
    plugin = output / "marketplace" / "plugins" / "efforts" / "plugin.json"
    original = plugin.read_bytes()

    # Complete marketplace passes reuse validation.
    unchanged = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert unchanged["action"] == "unchanged"

    # A failed publication must still restore the exact incumbent, including its missing file.
    selector = (output / "promoted-footprint.json").read_bytes()
    plugin.unlink()

    def fail_selector(_source: Path, _destination: Path) -> None:
        raise OSError("selector replacement failed")

    with monkeypatch.context() as attempt:
        attempt.setattr(producer, "_replace_selector", fail_selector)
        with pytest.raises(OSError, match="selector replacement failed"):
            producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert (output / "promoted-footprint.json").read_bytes() == selector
    assert not plugin.exists()

    repaired = producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    assert repaired["action"] == "promoted"
    assert "previous_backup" not in repaired
    assert plugin.read_bytes() == original


@pytest.mark.parametrize("unexpected_artifact", (None, "file", "directory"))
def test_promote_legacy_flat_footprint_without_marketplace_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unexpected_artifact: str | None,
) -> None:
    repo, _main_commit, dev_commit = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"
    producer.promote_local(repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv")
    selector = output / "promoted-footprint.json"
    manifest = json.loads(selector.read_text(encoding="utf-8"))
    assert manifest.get("marketplace_dir") is None
    del manifest["composition_tree"]
    selector.write_text(json.dumps(manifest), encoding="utf-8")
    rogue_receipt = output / "marketplace-manifest.json"
    if unexpected_artifact == "file":
        rogue_receipt.write_text("{}", encoding="utf-8")
    elif unexpected_artifact == "directory":
        rogue_receipt.mkdir()
        (rogue_receipt / "unexpected.json").write_text("{}", encoding="utf-8")

    promoted = producer.promote_local(
        repo, output, commit=dev_commit, apps=("demo-app",), uv="/fake/uv", force=True,
    )
    assert promoted["action"] == "promoted"
    assert not rogue_receipt.exists()
    if unexpected_artifact:
        assert "previous_backup" not in promoted
    else:
        backup = Path(promoted["previous_backup"])
        restored = producer.restore_local(tmp_path / "restored", backup)
        assert restored["action"] == "restored"
        assert "composition_tree" not in restored["manifest"]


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


def test_promote_local_session_lease_blocks_pruning_and_cleans_dead_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    first_gen_name = "legacy-gen-lease-001"
    first_gen_rel = f"generations/{first_gen_name}"
    (output / first_gen_rel / "marketplace" / "plugins" / "agent-worktrees").mkdir(parents=True)

    # Register a live PID-backed session lease for the current process.
    lease_file = producer_liveness.write_session_lease(
        output, first_gen_name, pid=os.getpid(), plugin="agent-worktrees",
    )
    assert lease_file is not None and lease_file.is_file()

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 101\n")
    dev2 = _commit(repo, "Second commit while session lease is active")
    second = producer.promote_local(
        repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
    )
    assert second["action"] == "promoted"
    assert (output / first_gen_rel).is_dir()
    assert lease_file.is_file()

    # Overwrite lease with a dead PID and mismatched start ticks (simulated PID reuse) -> pruned.
    stale_payload = json.loads(lease_file.read_text(encoding="utf-8"))
    stale_payload["pid"] = 999_999_999
    stale_payload.pop("ppid", None)
    stale_payload.pop("ppid_start_ticks", None)
    lease_file.write_text(json.dumps(stale_payload) + "\n", encoding="utf-8")

    # Also test PID-reuse detection on Linux /proc when start_ticks does not match current PID.
    reused_lease = producer_liveness.session_leases_dir(output, first_gen_name) / "reused.json"
    if sys.platform != "win32" and Path("/proc").is_dir():
        current_ticks = producer_liveness.current_process_start_ticks(os.getpid())
        assert current_ticks is not None
        reused_lease.write_text(
            json.dumps({
                "schema": producer_liveness.SESSION_LEASE_SCHEMA,
                "version": producer_liveness.SESSION_LEASE_VERSION,
                "generation": first_gen_name,
                "pid": os.getpid(),
                "process_start_ticks": current_ticks + 12345,
            }) + "\n",
            encoding="utf-8",
        )

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 102\n")
    dev3 = _commit(repo, "Third commit after session leases expired")
    third = producer.promote_local(
        repo, output, commit=dev3, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
    )
    assert third["action"] == "promoted"
    assert not (output / first_gen_rel).exists()
    assert not producer_liveness.session_leases_dir(output, first_gen_name).exists()


def test_promote_local_live_process_env_blocks_pruning_on_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform == "win32" or not Path("/proc").is_dir():
        pytest.skip("/proc live process inspection applies on Linux/WSL")
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    first_gen_rel = "generations/legacy-gen-env-001"
    plugin_root = output / first_gen_rel / "marketplace" / "plugins" / "agent-worktrees"
    plugin_root.mkdir(parents=True)

    # Spawn a live child holding only COPILOT_PLUGIN_ROOT in its environment (no lease file).
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        env={**os.environ, "COPILOT_PLUGIN_ROOT": str(plugin_root)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 201\n")
        dev2 = _commit(repo, "Second commit while live process references gen1")
        second = producer.promote_local(
            repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
        )
        assert second["action"] == "promoted"
        assert (output / first_gen_rel).is_dir()
    finally:
        child.terminate()
        child.wait(timeout=10)

    # After the process exits, subsequent promotion prunes the retired generation.
    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 202\n")
    dev3 = _commit(repo, "Third commit after process exit")
    third = producer.promote_local(
        repo, output, commit=dev3, apps=("demo-app",), uv="/fake/uv", retain_retired_seconds=0.0,
    )
    assert third["action"] == "promoted"
    assert not (output / first_gen_rel).exists()


def test_linux_proc_scanner_respects_generation_segment_boundaries(tmp_path: Path) -> None:
    output = tmp_path / "promoted"
    fake_proc = tmp_path / "proc"
    pid_dir = fake_proc / "42424"
    pid_dir.mkdir(parents=True)
    # Process references gen-10 (NOT gen-1).
    env_val = f"COPILOT_PLUGIN_ROOT={output}/generations/gen-10/marketplace/plugins/agent-worktrees\0"
    (pid_dir / "environ").write_bytes(env_val.encode("utf-8"))
    (pid_dir / "cmdline").write_bytes(b"node\0extension.mjs\0")

    detected = producer_liveness._linux_process_generations(
        output,
        frozenset({"gen-1", "gen-10"}),
        proc_root=fake_proc,
        self_pid=1,
        uid=None,
    )
    assert detected == frozenset({"gen-10"})


def test_promote_local_protect_generation_and_cli_options(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repo, _main_commit, dev1 = _make_repo(tmp_path)
    _install_fake_pipeline(monkeypatch)
    output = tmp_path / "promoted"

    first = producer.promote_local(repo, output, commit=dev1, apps=("demo-app",), uv="/fake/uv")
    assert first["action"] == "promoted"
    first_gen_name = "legacy-gen-protect-001"
    first_gen_rel = f"generations/{first_gen_name}"
    (output / first_gen_rel).mkdir(parents=True)

    _write_app(repo, "demo-app", "0.1.0-dev1", code="VALUE = 301\n")
    dev2 = _commit(repo, "Second commit protecting gen1")

    rc = producer.main([
        "--source-checkout", str(repo),
        "--output", str(output),
        "--commit", dev2,
        "--app", "demo-app",
        "--uv", "/fake/uv",
        "--retain-retired-seconds", "0",
        "--protect-generation", first_gen_rel,
    ])
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out)["action"] == "promoted"
    assert (output / first_gen_rel).is_dir()

    # Bare generation ID also protects; invalid names fail closed.
    assert producer_liveness.normalize_protected_generations([first_gen_name]) == frozenset({first_gen_name})
    with pytest.raises(producer.LocalPromotionError, match="Protected generation must be"):
        producer.promote_local(
            repo, output, commit=dev2, apps=("demo-app",), uv="/fake/uv",
            protected_generations=("../escape",),
        )


@pytest.mark.parametrize(
    ("plugin_name", "helper_rel"),
    [
        ("agent-worktrees", "plugins/agent-worktrees/extensions/agent-worktrees/generation-lease.mjs"),
        ("context-handoff", "plugins/context-handoff/extensions/context-handoff/generation-lease.mjs"),
    ],
)
def test_node_extension_generation_lease_preserves_surviving_parent_and_records_identities(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    plugin_name: str,
    helper_rel: str,
) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js unavailable")

    output = tmp_path / "promoted"
    gen_name = "abc123456789-deadbeef0001"
    plugin_root = output / "generations" / gen_name / "marketplace" / "plugins" / plugin_name
    plugin_root.mkdir(parents=True)
    (output / "promoted-footprint.json").write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint", "version": 1}) + "\n",
        encoding="utf-8",
    )

    helper_path = _TOOLS_DIR.parent / helper_rel
    # Non-promoted root must resolve to null without creating anything.
    noop_script = (
        f"import {{ acquireGenerationLease }} from {json.dumps(helper_path.as_uri())};"
        f"const res = await acquireGenerationLease({{ plugin: {json.dumps(plugin_name)}, pluginRoot: {json.dumps(str(tmp_path / 'unrelated'))} }});"
        "if (res !== null) process.exit(2);"
    )
    noop = subprocess.run(
        [node, "--input-type=module", "-e", noop_script],
        capture_output=True, text=True, timeout=15, check=False, creationflags=_CREATION_FLAGS,
    )
    assert noop.returncode == 0, noop.stderr

    # Live Node subprocess acquires async lease, then exits while its parent (this test process) stays alive.
    live_script = (
        f"import {{ acquireGenerationLease }} from {json.dumps(helper_path.as_uri())};"
        f"const lease = await acquireGenerationLease({{ plugin: {json.dumps(plugin_name)}, pluginRoot: {json.dumps(str(plugin_root))} }});"
        "if (!lease || !lease.path) process.exit(3);"
        "console.log(lease.path);"
        "process.stdin.resume();"
        "process.stdin.on('end', () => process.exit(0));"
    )
    child = subprocess.Popen(
        [node, "--input-type=module", "-e", live_script],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        creationflags=_CREATION_FLAGS,
    )
    try:
        assert child.stdout is not None and child.stdin is not None
        lease_path = Path(child.stdout.readline().strip())
        assert lease_path.is_file()
        lease_doc = json.loads(lease_path.read_text(encoding="utf-8"))
        assert lease_doc["pid"] == child.pid
        assert lease_doc["ppid"] == os.getpid()
        if sys.platform == "darwin":
            assert isinstance(lease_doc.get("process_start_id"), str) and lease_doc["process_start_id"]
            assert isinstance(lease_doc.get("ppid_start_id"), str) and lease_doc["ppid_start_id"]
        elif sys.platform == "win32":
            assert isinstance(lease_doc.get("process_start_ticks"), str) and lease_doc["process_start_ticks"].isdigit()
            assert isinstance(lease_doc.get("ppid_start_ticks"), str) and lease_doc["ppid_start_ticks"].isdigit()
            assert int(lease_doc["process_start_ticks"]) > (1 << 53)
            assert int(lease_doc["ppid_start_ticks"]) > (1 << 53)
        else:
            assert isinstance(lease_doc.get("process_start_ticks"), int)
            assert isinstance(lease_doc.get("ppid_start_ticks"), int)

        monkeypatch.setattr(
            producer_liveness, "live_process_generations", lambda *_a, **_kw: frozenset(),
        )
        producer_fs.prune_inactive_entries(
            output, active_generation="newer-active-gen", retain_retired_seconds=0.0,
        )
        assert (output / "generations" / gen_name).is_dir()

        # Extension exits cleanly while parent session remains alive: lease MUST stay on disk and still protect.
        child.stdin.close()
        assert child.wait(timeout=10) == 0
        assert lease_path.is_file()
        producer_fs.prune_inactive_entries(
            output, active_generation="newer-active-gen", retain_retired_seconds=0.0,
        )
        assert (output / "generations" / gen_name).is_dir()
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=10)

    # Simulate parent PID reuse (mismatched creation identity) -> pruner collects stale lease and generation.
    reused_doc = json.loads(lease_path.read_text(encoding="utf-8"))
    if sys.platform == "darwin":
        reused_doc["ppid_start_id"] = "Thu Jan  1 00:00:00 1970"
    elif sys.platform == "win32":
        reused_doc["ppid_start_ticks"] = str(int(reused_doc["ppid_start_ticks"]) + 999999)
    else:
        reused_doc["ppid_start_ticks"] = int(reused_doc["ppid_start_ticks"]) + 999999
    lease_path.write_text(json.dumps(reused_doc) + "\n", encoding="utf-8")

    producer_fs.prune_inactive_entries(
        output, active_generation="newer-active-gen", retain_retired_seconds=0.0,
    )
    assert not (output / "generations" / gen_name).exists()
    assert not lease_path.exists()


def test_reclamation_synchronization_prevents_concurrent_lease_race(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_name = "gen-race-001"
    gen_dir = output / "generations" / gen_name
    (gen_dir / "marketplace" / "plugins" / "agent-worktrees").mkdir(parents=True)
    (output / "promoted-footprint.json").write_text(
        json.dumps({"schema": "copilot-extensions.promoted-footprint", "version": 1}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        producer_liveness, "live_process_generations", lambda *_a, **_kw: frozenset(),
    )

    # Interleaving A: writer registers a live lease just before the pruner writes `.reclaiming`.
    # The pruner's post-tombstone revalidation MUST observe the lease and abort deletion.
    real_create_reclaiming = producer_liveness.create_reclaiming_marker
    raced_lease: list[Path | None] = []

    def interleave_before_tombstone(target_out: Path, target_gen: str) -> Path | None:
        raced_lease.append(
            producer_liveness.write_session_lease(target_out, target_gen, pid=os.getpid(), plugin="agent-worktrees")
        )
        return real_create_reclaiming(target_out, target_gen)

    monkeypatch.setattr(producer_liveness, "create_reclaiming_marker", interleave_before_tombstone)
    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
    )
    assert len(raced_lease) == 1 and raced_lease[0] is not None and raced_lease[0].is_file()
    assert gen_dir.is_dir()
    assert not producer_liveness.reclaiming_marker_path(output, gen_name).exists()
    raced_lease[0].unlink(missing_ok=True)
    monkeypatch.setattr(producer_liveness, "create_reclaiming_marker", real_create_reclaiming)

    # Interleaving B: `.reclaiming` is already published -> both Python and Node writers refuse registration.
    tombstone = producer_liveness.create_reclaiming_marker(output, gen_name)
    assert tombstone is not None and tombstone.is_file()
    assert producer_liveness.write_session_lease(output, gen_name, pid=os.getpid(), plugin="agent-worktrees") is None
    node = shutil.which("node")
    if node:
        helper_path = _TOOLS_DIR.parent / "plugins/agent-worktrees/extensions/agent-worktrees/generation-lease.mjs"
        plugin_root = gen_dir / "marketplace" / "plugins" / "agent-worktrees"
        script = (
            f"import {{ acquireGenerationLease }} from {json.dumps(helper_path.as_uri())};"
            f"const res = await acquireGenerationLease({{ plugin: 'agent-worktrees', pluginRoot: {json.dumps(str(plugin_root))} }});"
            "if (res !== null) process.exit(4);"
        )
        proc = subprocess.run(
            [node, "--input-type=module", "-e", script],
            capture_output=True, text=True, timeout=15, check=False, creationflags=_CREATION_FLAGS,
        )
        assert proc.returncode == 0, proc.stderr
    tombstone.unlink(missing_ok=True)


def test_darwin_process_generations_checks_env_lsof_and_fails_conservatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_dir = output / "generations"
    candidates = frozenset({"gen-env", "gen-fd", "gen-free"})

    def fake_run_ok(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        if argv[0] == "ps":
            assert "-E" in argv
            out = f"node ext.mjs COPILOT_PLUGIN_ROOT={gen_dir}/gen-env/marketplace/plugins/agent-worktrees\n"
            return SimpleNamespace(returncode=0, stdout=out.encode("utf-8"), stderr=b"")
        assert argv[0] == "lsof"
        out = f"p123\nn{gen_dir}/gen-fd/marketplace/plugins/agent-worktrees/hooks.json\n"
        return SimpleNamespace(returncode=0, stdout=out.encode("utf-8"), stderr=b"")

    monkeypatch.setattr(subprocess, "run", fake_run_ok)
    detected = producer_liveness._darwin_process_generations(output, candidates, uid=501)
    assert detected == frozenset({"gen-env", "gen-fd"})

    # If lsof fails, absence of references cannot be established -> retain all candidates conservatively.
    def fake_run_lsof_fail(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        if argv[0] == "ps":
            return SimpleNamespace(returncode=0, stdout=b"zsh\n", stderr=b"")
        return SimpleNamespace(returncode=1, stdout=b"", stderr=b"lsof: permission denied\n")

    monkeypatch.setattr(subprocess, "run", fake_run_lsof_fail)
    assert producer_liveness._darwin_process_generations(output, candidates, uid=501) == candidates


def test_windows_process_generations_detects_peb_references_and_classifies_ownership(
    tmp_path: Path,
) -> None:
    output = tmp_path / "promoted"
    gen_dir = output / "generations"
    candidates = frozenset({"gen-1", "gen-10", "gen-cwd"})

    # Case 1: Environment-only and CWD references detected (case-insensitive, mixed separators, boundary-safe).
    win_env = f"COPILOT_PLUGIN_ROOT={str(gen_dir).upper()}\\GEN-10\\marketplace\\plugins\\agent-worktrees"
    win_cwd = f"{str(gen_dir).replace(os.sep, '/')}/gen-cwd/marketplace"
    detected = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: [
            (100, "copilot.exe", True),
            (101, "node.exe", True),
            (102, "notepad.exe", True),
            (103, "node.exe", False),  # other user's inaccessible node.exe must be skipped
        ],
        inspect_process=lambda pid: {
            100: (True, win_env),
            101: (True, win_cwd),
            102: (True, "notepad.exe C:\\temp\\notes.txt"),
            103: (False, ""),
        }[pid],
    )
    assert detected == frozenset({"gen-10", "gen-cwd"})

    # Case 2: Inaccessible same-user process of ANY executable name (e.g. python.exe) retains conservatively.
    retained_same_user_python = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: [(200, "python.exe", True)],
        inspect_process=lambda _pid: (False, ""),
    )
    assert retained_same_user_python == candidates

    # Case 3: Inaccessible OTHER-user node.exe/copilot.exe is ignored and does NOT pin generations.
    clean_other_user = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: [(201, "node.exe", False), (202, "copilot.exe", False)],
        inspect_process=lambda _pid: (False, ""),
    )
    assert clean_other_user == frozenset()

    # Case 4: Snapshot failure -> conservative retention of all candidates.
    retained_snap_fail = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: None,
        inspect_process=lambda _pid: (True, ""),
    )
    assert retained_snap_fail == candidates

    # Case 5: Truncated/partial PEB read (inspected=False with partial text) -> conservative retention.
    retained_truncated = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: [(250, "python.exe", True)],
        inspect_process=lambda _pid: (False, "python.exe script.py"),
    )
    assert retained_truncated == candidates

    # Case 6: No references and all same-user processes inspectable -> empty set (safe to prune).
    clean = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        list_processes=lambda: [(300, "copilot.exe", True)],
        inspect_process=lambda _pid: (True, "COPILOT_PLUGIN_ROOT=C:\\other\\path"),
    )
    assert clean == frozenset()


def test_lossless_64bit_windows_filetime_comparison_in_session_leases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Realistic 2026 Windows FILETIME (> 2^53) differing only in the lowest digit.
    exact_filetime = 134150000000000001
    reused_filetime = 134150000000000002
    assert exact_filetime > (1 << 53)
    assert producer_liveness._optional_int(str(exact_filetime)) == exact_filetime
    assert producer_liveness._optional_int(str(reused_filetime)) == reused_filetime

    output = tmp_path / "promoted"
    gen_name = "gen-win-filetime"
    sessions_dir = producer_liveness.session_leases_dir(output, gen_name)
    sessions_dir.mkdir(parents=True)
    lease_path = sessions_dir / "ext-agent-worktrees-777.json"
    lease_path.write_text(
        json.dumps({
            "schema": producer_liveness.SESSION_LEASE_SCHEMA,
            "version": producer_liveness.SESSION_LEASE_VERSION,
            "generation": gen_name,
            "pid": 777,
            "process_start_ticks": str(exact_filetime),
        }) + "\n",
        encoding="utf-8",
    )

    observed_args: list[tuple[int, int | None]] = []

    def fake_pid_is_alive(
        pid: int,
        *,
        start_ticks: int | None = None,
        start_id: str | None = None,
        proc_root: Path = Path("/proc"),
        deadline: float | None = None,
        start_id_cache: dict[int, str | None] | None = None,
    ) -> bool:
        del start_id, proc_root, deadline, start_id_cache
        observed_args.append((pid, start_ticks))
        return start_ticks == exact_filetime

    monkeypatch.setattr(producer_liveness, "pid_is_alive", fake_pid_is_alive)
    assert producer_liveness.has_live_session_leases(output, gen_name) is True
    assert observed_args == [(777, exact_filetime)]

    # Mismatch in the lowest digit (impossible if truncated through float64) rejects the stale lease.
    lease_path.write_text(
        json.dumps({
            "schema": producer_liveness.SESSION_LEASE_SCHEMA,
            "version": producer_liveness.SESSION_LEASE_VERSION,
            "generation": gen_name,
            "pid": 777,
            "process_start_ticks": str(reused_filetime),
        }) + "\n",
        encoding="utf-8",
    )
    assert producer_liveness.has_live_session_leases(output, gen_name) is False
    assert not lease_path.exists()


def test_prune_batches_host_censuses_and_honors_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_root = output / "generations"
    gen_root.mkdir(parents=True)
    for idx in range(5):
        (gen_root / f"gen-old-{idx}").mkdir()
    (gen_root / "gen-active").mkdir()

    census_calls: list[tuple[frozenset[str], float | None]] = []

    def counting_census(
        _out: Path, candidates: frozenset[str], *, deadline: float | None = None,
    ) -> frozenset[str]:
        census_calls.append((candidates, deadline))
        return frozenset()

    monkeypatch.setattr(producer_liveness, "live_process_generations", counting_census)

    # Already-expired deadline exits cleanly without performing any census or deletion.
    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
        deadline=time.monotonic() - 1.0,
    )
    assert census_calls == []
    assert (gen_root / "gen-old-0").is_dir()

    # Pruning 5 unheld generations performs at most 2 host censuses (1 initial + 1 batched recheck), never N+1.
    prune_deadline = time.monotonic() + 30.0
    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
        deadline=prune_deadline,
    )
    assert len(census_calls) == 2
    assert all(call_deadline == prune_deadline for _, call_deadline in census_calls)
    assert all(not (gen_root / f"gen-old-{idx}").exists() for idx in range(5))
    assert (gen_root / "gen-active").is_dir()


def test_linux_proc_incomplete_truncated_and_nondumpable_retains_candidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform == "win32":
        pytest.skip("Linux /proc inspection test")
    output = tmp_path / "promoted"
    candidates = frozenset({"gen-a", "gen-b"})

    # Case 1: Truncated environ (> _MAX_PROC_READ_BYTES) conservatively retains all candidates.
    proc_trunc = tmp_path / "proc-trunc"
    pid_trunc = proc_trunc / "51001"
    pid_trunc.mkdir(parents=True)
    monkeypatch.setattr(producer_liveness, "_MAX_PROC_READ_BYTES", 64)
    (pid_trunc / "environ").write_bytes(b"A=1\0" * 30)
    (pid_trunc / "cmdline").write_bytes(b"python\0")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_trunc, self_pid=1, uid=None,
    ) == candidates

    # Case 2: Unreadable environ (EACCES) on same-user process retains all candidates.
    proc_perm = tmp_path / "proc-perm"
    pid_perm = proc_perm / "51002"
    pid_perm.mkdir(parents=True)
    (pid_perm / "environ").write_bytes(b"SECRET=1\0")
    (pid_perm / "cmdline").write_bytes(b"python\0")
    real_open = Path.open

    def deny_environ(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "environ" and self.parent == pid_perm:
            raise PermissionError(errno.EACCES, "non-dumpable process")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_environ)
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_perm, self_pid=1, uid=None,
    ) == candidates

    # Case 3: Root-owned /proc/<pid> with status Uid listing current user is classified as same-user.
    proc_nondump = tmp_path / "proc-nondump"
    pid_nd = proc_nondump / "51003"
    pid_nd.mkdir(parents=True)
    (pid_nd / "status").write_text("Name:\tcopilot\nUid:\t1001\t1001\t1001\t1001\n", encoding="utf-8")
    fake_entry = cast(Any, SimpleNamespace(stat=lambda follow_symlinks=False: SimpleNamespace(st_uid=0)))
    assert producer_liveness._linux_proc_matches_uid(fake_entry, pid_nd, 1001) is True
    assert producer_liveness._linux_proc_matches_uid(fake_entry, pid_nd, 2002) is False


def test_atomic_reclaim_preserves_all_files_on_open_handle_rename_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_name = "gen-open-handle"
    gen_dir = output / "generations" / gen_name
    sibling_file = gen_dir / "marketplace" / "plugins" / "agent-worktrees" / "hooks.json"
    sibling_file.parent.mkdir(parents=True)
    sibling_file.write_text('{"version": 1}\n', encoding="utf-8")
    (output / "generations" / "gen-active").mkdir(parents=True)
    monkeypatch.setattr(
        producer_liveness, "live_process_generations", lambda *_a, **_kw: frozenset(),
    )

    real_rename = os.rename

    def refuse_gen_rename(src: Any, dst: Any) -> None:
        if Path(src) == gen_dir:
            raise PermissionError(errno.EACCES, "open file handle under generation")
        real_rename(src, dst)

    monkeypatch.setattr(os, "rename", refuse_gen_rename)
    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
    )
    # Entire generation including sibling payload files remains untouched; no `.reclaiming` leak.
    assert sibling_file.is_file()
    assert not producer_liveness.reclaiming_marker_path(output, gen_name).exists()


def test_deadline_expiry_during_inspection_retains_conservatively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_name = "gen-deadline"
    candidates = frozenset({gen_name})

    # Mid-inspection deadline expiry during Windows process inspection retains candidates.
    ticks = iter([100.0, 100.0, 105.0])  # expires before inspecting second process
    monkeypatch.setattr(time, "monotonic", lambda: next(ticks, 105.0))
    retained_win = producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=999,
        deadline=101.0,
        list_processes=lambda: [(10, "a.exe", True), (11, "b.exe", True)],
        inspect_process=lambda _pid: (True, ""),
    )
    assert retained_win == candidates

    # Mid-inspection deadline expiry during session-lease inspection conservatively returns True.
    sessions_dir = producer_liveness.session_leases_dir(output, gen_name)
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "lease-1.json").write_text(
        json.dumps({
            "schema": producer_liveness.SESSION_LEASE_SCHEMA,
            "version": producer_liveness.SESSION_LEASE_VERSION,
            "generation": gen_name,
            "pid": 999_999_999,
        }) + "\n",
        encoding="utf-8",
    )
    assert producer_liveness.has_live_session_leases(
        output, gen_name, deadline=time.monotonic() - 1.0,
    ) is True
    assert (sessions_dir / "lease-1.json").is_file()


def test_darwin_start_id_rejects_reused_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)
    monkeypatch.setattr(
        producer_liveness,
        "_read_darwin_start_id",
        lambda _pid, *, deadline=None: "Mon Dec 14 04:50:12 2026",
    )
    absent_proc = tmp_path / "no-proc"
    assert producer_liveness.pid_is_alive(
        4242, start_id="Mon Dec 14 04:50:12 2026", proc_root=absent_proc,
    )
    assert not producer_liveness.pid_is_alive(
        4242, start_id="Sun Dec 13 01:00:00 2026", proc_root=absent_proc,
    )


def test_updater_self_pid_container_reader_and_truncated_keyring_comm(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    candidates = frozenset({"gen-self", "gen-container", "gen-free"})

    # 1. Windows updater's own PID is inspected (only system PIDs 0 and 4 are excluded).
    self_pid = os.getpid()
    win_gen_root = str(output / "generations").replace("/", "\\")
    win_self_env = f"COPILOT_PLUGIN_ROOT={win_gen_root}\\gen-self\\marketplace\\plugins\\agent-worktrees"
    assert producer_liveness._windows_process_generations(
        output,
        candidates,
        self_pid=self_pid,
        list_processes=lambda: [(0, "System Idle", True), (4, "System", True), (self_pid, "python.exe", True)],
        inspect_process=lambda pid: (True, win_self_env if pid == self_pid else ""),
    ) == frozenset({"gen-self"})

    if sys.platform == "win32":
        return

    # 2. Linux: self PID, readable container reader (docker cgroup), and 15-byte gnome-keyring-d comm.
    fake_proc = tmp_path / "proc"
    (fake_proc / "self").mkdir(parents=True)
    (fake_proc / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")

    # Self PID referencing gen-self via COPILOT_PLUGIN_ROOT.
    p_self = fake_proc / str(self_pid)
    p_self.mkdir()
    (p_self / "environ").write_bytes(
        f"COPILOT_PLUGIN_ROOT={output}/generations/gen-self/marketplace/plugins/agent-worktrees\0".encode("utf-8")
    )
    (p_self / "cmdline").write_bytes(b"python\0")

    # Container process (docker cgroup) with readable bind-mounted reference to gen-container.
    p_ctr = fake_proc / "61001"
    p_ctr.mkdir()
    (p_ctr / "cgroup").write_text("0::/system.slice/docker-abc123.scope\n", encoding="utf-8")
    (p_ctr / "environ").write_bytes(
        f"COPILOT_PLUGIN_ROOT={output}/generations/gen-container/marketplace/plugins/agent-worktrees\0".encode("utf-8")
    )
    (p_ctr / "cmdline").write_bytes(b"copilot\0")

    # Non-dumpable gnome-keyring-d (kernel-truncated 15-byte comm) must NOT falsely retain gen-free.
    p_kr = fake_proc / "61002"
    p_kr.mkdir()
    (p_kr / "comm").write_text("gnome-keyring-d\n", encoding="utf-8")
    (p_kr / "status").write_text("Name:\tgnome-keyring-d\nUid:\t1001\t1001\t1001\t1001\nCapEff:\t0000000000000000\n", encoding="utf-8")
    (p_kr / "environ").write_bytes(b"")
    (p_kr / "cmdline").write_bytes(b"gnome-keyring-daemon\0")

    real_open = Path.open

    def deny_keyring_environ(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "environ" and self.parent == p_kr:
            raise PermissionError(errno.EACCES, "non-dumpable keyring")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_keyring_environ)
    detected = producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, self_pid=self_pid, uid=None,
    )
    assert detected == frozenset({"gen-self", "gen-container"})

    # 3. Unreadable container process: retained conservatively if mountinfo includes output (or is absent),
    #    ignored only when mountinfo proves no mount overlaps output.
    output.mkdir(parents=True, exist_ok=True)
    st = output.resolve().stat()
    dev_id = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    proc_ctr_err = tmp_path / "proc-ctr-err"
    (proc_ctr_err / "self").mkdir(parents=True)
    (proc_ctr_err / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")
    p_unreadable = proc_ctr_err / "62001"
    p_unreadable.mkdir()
    (p_unreadable / "cgroup").write_text("0::/system.slice/docker-deadbeef.scope\n", encoding="utf-8")
    (p_unreadable / "environ").write_bytes(b"")
    (p_unreadable / "cmdline").write_bytes(b"copilot\0")

    def deny_unreadable_ctr(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "environ" and self.parent == p_unreadable:
            raise PermissionError(errno.EACCES, "unreadable container")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_unreadable_ctr)
    # Case 3a: bind mount covers output -> conservatively retain all candidates.
    (p_unreadable / "mountinfo").write_text(
        f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_ctr_err, self_pid=self_pid, uid=None,
    ) == candidates

    # Case 3b: mountinfo proves no mount overlaps output -> does not falsely retain.
    (p_unreadable / "mountinfo").write_text(
        f"10 1 {dev_id} /opt/unrelated-app /app ro - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_ctr_err, self_pid=self_pid, uid=None,
    ) == frozenset()

    # Case 4: readable container processes referencing generation through differently named bind mounts
    # (covering both Docker and Podman libpod-<id>.scope cgroups).
    for cgroup_line in (
        "0::/system.slice/docker-bind1234.scope\n",
        "0::/user.slice/user-1001.slice/user@1001.service/user.slice/libpod-deadbeef.scope\n",
    ):
        proc_ctr_bind = tmp_path / ("proc-ctr-bind-" + ("libpod" if "libpod" in cgroup_line else "docker"))
        (proc_ctr_bind / "self").mkdir(parents=True)
        (proc_ctr_bind / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")
        p_bind = proc_ctr_bind / "62002"
        p_bind.mkdir()
        (p_bind / "cgroup").write_text(cgroup_line, encoding="utf-8")
        (p_bind / "mountinfo").write_text(
            f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
            encoding="utf-8",
        )
        (p_bind / "environ").write_bytes(
            b"COPILOT_PLUGIN_ROOT=/workspace/promoted/generations/gen-container/marketplace/plugins/agent-worktrees\0"
        )
        (p_bind / "cmdline").write_bytes(b"copilot\0")
        assert producer_liveness._linux_process_generations(
            output, candidates, proc_root=proc_ctr_bind, self_pid=self_pid, uid=None,
        ) == frozenset({"gen-container"})

    # Case 5: non-root updater (uid=1001) + root-owned Docker container (Uid: 0) with bind mount covering output.
    proc_root_ctr = tmp_path / "proc-root-ctr"
    (proc_root_ctr / "self").mkdir(parents=True)
    (proc_root_ctr / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")
    p_root = proc_root_ctr / "62003"
    p_root.mkdir()
    (p_root / "cgroup").write_text("0::/system.slice/docker-root1234.scope\n", encoding="utf-8")
    (p_root / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\n", encoding="utf-8")
    (p_root / "mountinfo").write_text(
        f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    (p_root / "environ").write_bytes(
        b"COPILOT_PLUGIN_ROOT=/workspace/promoted/generations/gen-container/marketplace/plugins/agent-worktrees\0"
    )
    (p_root / "cmdline").write_bytes(b"copilot\0")
    monkeypatch.setattr(
        producer_linux, "linux_proc_matches_uid", lambda _e, _d, _u: False,
    )
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_root_ctr, self_pid=self_pid, uid=1001,
    ) == frozenset({"gen-container"})

    # Case 5b: unreadable root-owned container with overlapping mount AND nonzero CapEff retains conservatively.
    (p_root / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nCapEff:\t00000000a80425fb\n", encoding="utf-8")

    def deny_root_ctr(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.name == "environ" and self.parent == p_root:
            raise PermissionError(errno.EACCES, "root-owned container")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_root_ctr)
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=proc_root_ctr, self_pid=self_pid, uid=1001,
    ) == candidates
    monkeypatch.setattr(Path, "open", real_open)

    # Case 6: cross-PID-namespace session lease resolution (container-local PID/PPID mapped via ns/pid + NSpid)
    # with pass-scoped caching so multiple foreign-namespace leases perform only one /proc enumeration.
    proc_ns = tmp_path / "proc-pidns"
    (proc_ns / "self" / "ns").mkdir(parents=True)
    (proc_ns / "self" / "ns" / "pid").symlink_to("pid:[4026531836]")
    (proc_ns / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")
    # Host PID 70001 is the surviving container parent (inner PID 1 in pid:[4026539999]).
    p_host = proc_ns / "70001"
    (p_host / "ns").mkdir(parents=True)
    (p_host / "ns" / "pid").symlink_to("pid:[4026539999]")
    (p_host / "stat").write_text("70001 (copilot) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 55555 0 0\n", encoding="utf-8")
    (p_host / "status").write_text("Name:\tcopilot\nNSpid:\t70001\t1\n", encoding="utf-8")

    ns_out = tmp_path / "promoted-ns"
    ns_gen = "gen-pidns-001"
    sdir = producer_liveness.session_leases_dir(ns_out, ns_gen)
    sdir.mkdir(parents=True)
    lease_file = sdir / "ext-agent-worktrees-42.json"
    lease_file_2 = sdir / "ext-context-handoff-43.json"
    for target_file, ext_pid in ((lease_file, 42), (lease_file_2, 43)):
        target_file.write_text(
            json.dumps({
                "schema": producer_liveness.SESSION_LEASE_SCHEMA,
                "version": producer_liveness.SESSION_LEASE_VERSION,
                "generation": ns_gen,
                "pid": ext_pid,
                "process_start_ticks": 66666,
                "ppid": 1,
                "ppid_start_ticks": 55555,
                "pid_namespace": "pid:[4026539999]",
            }) + "\n",
            encoding="utf-8",
        )
    scan_count = 0
    real_build_index = producer_linux.build_foreign_pid_namespace_index

    def counting_build_index(
        proc_root_arg: Path = Path("/proc"), *, deadline: float | None = None,
    ) -> tuple[bool, dict[str, dict[int, int]]]:
        nonlocal scan_count
        scan_count += 1
        return real_build_index(proc_root_arg, deadline=deadline)

    monkeypatch.setattr(producer_linux, "build_foreign_pid_namespace_index", counting_build_index)
    shared_ns_cache: dict[str, tuple[bool, dict[str, dict[int, int]]]] = {}
    # Surviving parent inside foreign PID namespace retains both leases with only ONE /proc index scan.
    assert producer_liveness.has_live_session_leases(
        ns_out, ns_gen, proc_root=proc_ns, foreign_ns_cache=shared_ns_cache,
    ) is True
    assert producer_liveness.has_live_session_leases(
        ns_out, ns_gen, proc_root=proc_ns, foreign_ns_cache=shared_ns_cache,
    ) is True
    assert scan_count == 1
    assert lease_file.is_file() and lease_file_2.is_file()
    # Once the container parent exits, a fresh cache cleans up both foreign-namespace leases.
    shutil.rmtree(p_host)
    assert producer_liveness.has_live_session_leases(ns_out, ns_gen, proc_root=proc_ns) is False
    assert not lease_file.exists() and not lease_file_2.exists()


def test_prune_bounds_simultaneous_lease_fds_across_large_backlog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    output = tmp_path / "promoted"
    gen_root = output / "generations"
    gen_root.mkdir(parents=True)
    for idx in range(40):
        (gen_root / f"gen-backlog-{idx:02d}").mkdir()
    (gen_root / "gen-active").mkdir()

    active_leases = 0
    max_active_leases = 0
    real_try_lease = producer_fs._try_exclusive_lease

    @contextmanager
    def tracking_lease(lease_path: Path) -> Any:
        nonlocal active_leases, max_active_leases
        with real_try_lease(lease_path) as acquired:
            active_leases += 1
            max_active_leases = max(max_active_leases, active_leases)
            try:
                yield acquired
            finally:
                active_leases -= 1

    census_calls: list[int] = []

    def counting_census(_out: Path, cands: frozenset[str], *, deadline: float | None = None) -> frozenset[str]:
        del deadline
        assert active_leases == 0, "no lease FDs may remain open during host census"
        census_calls.append(len(cands))
        return frozenset()

    monkeypatch.setattr(producer_fs, "_try_exclusive_lease", tracking_lease)
    monkeypatch.setattr(producer_liveness, "live_process_generations", counting_census)

    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
    )
    assert max_active_leases == 1
    assert len(census_calls) == 2
    assert all(not (gen_root / f"gen-backlog-{idx:02d}").exists() for idx in range(40))
    assert (gen_root / "gen-active").is_dir()


def test_darwin_lease_checks_batch_and_cache_parent_ps_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    output = tmp_path / "promoted"
    gen_root = output / "generations"
    gen_root.mkdir(parents=True)
    (gen_root / "gen-1").mkdir()
    (gen_root / "gen-2").mkdir()
    (gen_root / "gen-active").mkdir()

    parent_pid = 88001
    parent_lstart = "Mon Dec 14 04:50:12 2026"
    # Four duplicate parent-backed leases (2 plugins x 2 generations) referencing the same surviving parent.
    for gen_name in ("gen-1", "gen-2"):
        sdir = producer_liveness.session_leases_dir(output, gen_name)
        sdir.mkdir(parents=True)
        for idx, plugin in enumerate(("agent-worktrees", "context-handoff")):
            (sdir / f"ext-{plugin}-{idx}.json").write_text(
                json.dumps({
                    "schema": producer_liveness.SESSION_LEASE_SCHEMA,
                    "version": producer_liveness.SESSION_LEASE_VERSION,
                    "generation": gen_name,
                    "pid": 99000 + idx,
                    "process_start_id": "Mon Dec 14 04:50:13 2026",
                    "ppid": parent_pid,
                    "ppid_start_id": parent_lstart,
                }) + "\n",
                encoding="utf-8",
            )

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        producer_liveness, "live_process_generations", lambda *_a, **_kw: frozenset(),
    )

    def fake_kill(pid: int, _sig: int) -> None:
        if pid != parent_pid:
            raise ProcessLookupError(errno.ESRCH, "exited extension")

    monkeypatch.setattr(os, "kill", fake_kill)

    ps_calls: list[list[str]] = []

    def fake_run(argv: list[str], **_kwargs: Any) -> SimpleNamespace:
        ps_calls.append(argv)
        return SimpleNamespace(returncode=0, stdout=f"{parent_pid} {parent_lstart}\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # First check directly with a shared cache (and via prune_inactive_entries): only 1 ps call for parent_pid!
    producer_fs.prune_inactive_entries(
        output, active_generation="gen-active", retain_retired_seconds=0.0,
    )
    assert (gen_root / "gen-1").is_dir()
    assert (gen_root / "gen-2").is_dir()
    assert len(ps_calls) == 1
    assert ps_calls[0][0] == "ps"


@pytest.mark.skipif(sys.platform == "win32", reason="Linux /proc cgroup and mountinfo checks")
def test_host_containerd_and_podman_services_do_not_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host systemd containerd.service / podman.service daemons must not be misclassified as containers,
    while service-owned `--cgroups=disabled` containers remain detected in both scans."""
    if sys.platform == "win32":
        return

    assert not producer_linux._cgroup_indicates_container("0::/system.slice/containerd.service\n")
    assert not producer_linux._cgroup_indicates_container("0::/system.slice/docker.service\n")
    assert not producer_linux._cgroup_indicates_container("0::/system.slice/podman.service\n")
    assert not producer_linux._cgroup_indicates_container("0::/system.slice/podman-auto-update.service\n")
    assert producer_linux._cgroup_indicates_container("0::/system.slice/docker-6b37de88.scope\n")
    assert producer_linux._cgroup_indicates_container("0::/docker/6b37de88\n")
    assert producer_linux._cgroup_indicates_container("0::/kubepods.slice/cri-containerd-abc.scope\n")
    assert producer_linux._cgroup_indicates_container("0::/containerd/default/abc\n")
    assert producer_linux._cgroup_indicates_container(
        "0::/user.slice/user-1001.slice/user@1001.service/user.slice/libpod-deadbeef.scope/container\n"
    )
    assert producer_linux._cgroup_indicates_container("0::/podman/deadbeef\n")

    output = tmp_path / "promoted"
    output.mkdir()
    st = output.resolve().stat()
    dev_id = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    candidates = frozenset({"gen-retired"})

    fake_proc = tmp_path / "proc"
    (fake_proc / "self").mkdir(parents=True)
    (fake_proc / "self" / "cgroup").write_text("0::/user.slice/user-1001.slice\n", encoding="utf-8")
    (fake_proc / "self" / "mountinfo").write_text(
        f"10 1 {dev_id} / / rw - ext4 /dev/sda rw\n", encoding="utf-8",
    )

    # Root-owned host containerd & containerd-shim processes share the host root mount
    # and have unreadable environ / ns/pid for unprivileged callers.
    for pid_str, comm in (("744", "containerd"), ("7595", "containerd-shim"), ("7600", "podman")):
        p = fake_proc / pid_str
        p.mkdir()
        svc = "podman.service" if comm == "podman" else "containerd.service"
        (p / "cgroup").write_text(f"0::/system.slice/{svc}\n", encoding="utf-8")
        (p / "stat").write_text(f"{pid_str} ({comm}) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 100 0 0\n", encoding="utf-8")
        (p / "status").write_text(f"Name:\t{comm}\nUid:\t0\t0\t0\t0\nCapEff:\t000001ffffffffff\nNSpid:\t{pid_str}\n", encoding="utf-8")
        (p / "mountinfo").write_text(f"10 1 {dev_id} / / rw - ext4 /dev/sda rw\n", encoding="utf-8")
        (p / "environ").write_bytes(b"")
        (p / "cmdline").write_bytes(comm.encode("utf-8") + b"\0")
        (p / "ns").mkdir()

    # Container process transitioning to zombie (mountinfo raises EINVAL, stat reports Z).
    p_z = fake_proc / "7777"
    p_z.mkdir()
    (p_z / "cgroup").write_text("0::/system.slice/docker-deadbeef.scope\n", encoding="utf-8")
    (p_z / "stat").write_text("7777 (git) Z 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 200 0 0\n", encoding="utf-8")
    (p_z / "status").write_text("Name:\tgit\nUid:\t0\t0\t0\t0\nNSpid:\t7777\t42\n", encoding="utf-8")
    (p_z / "mountinfo").write_text("", encoding="utf-8")

    monkeypatch.setattr(producer_linux, "linux_proc_matches_uid", lambda _e, _d, _u: False)

    real_open = Path.open
    real_readlink = os.readlink

    def fake_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self.parent in {fake_proc / "744", fake_proc / "7595", fake_proc / "7600"} and self.name == "environ":
            raise PermissionError(errno.EACCES, "root host daemon")
        if self == p_z / "mountinfo":
            raise OSError(errno.EINVAL, "Invalid argument")
        return real_open(self, *args, **kwargs)

    def fake_readlink(path: Any, *args: Any, **kwargs: Any) -> Any:
        text = os.fsdecode(path)
        if text.endswith("/ns/pid") and any(f"/{pid}/ns/pid" in text for pid in ("744", "7595", "7600")):
            raise PermissionError(errno.EACCES, "root host daemon ns/pid")
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open)
    monkeypatch.setattr(os, "readlink", fake_readlink)

    # 1. Host containerd/podman services must NOT fail-closed live_process_generations.
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == frozenset()

    # 2. Host containerd/podman services must NOT mark foreign PID namespace index inconclusive.
    inconclusive, _ns_index = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive is False

    # 3. Direct check: zombie container mountinfo EINVAL is treated as exited (mount_ok=True, no mounts).
    fp_mount = (dev_id, output.resolve().as_posix())
    assert producer_linux._linux_container_mount_prefixes(p_z, fp_mount) == (True, (), set())

    # 4. Service-owned container (`podman run --cgroups=disabled` under `podman-demo.service`):
    #    root-owned, nested PID namespace (`NSpid: 8801 1`), bind-mounted footprint, unreadable environ + ns/pid.
    p_svc_ctr = fake_proc / "8801"
    p_svc_ctr.mkdir()
    (p_svc_ctr / "cgroup").write_text("0::/system.slice/podman-demo.service\n", encoding="utf-8")
    (p_svc_ctr / "stat").write_text("8801 (copilot) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 300 0 0\n", encoding="utf-8")
    (p_svc_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8801\t1\n", encoding="utf-8")
    (p_svc_ctr / "mountinfo").write_text(
        f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    (p_svc_ctr / "environ").write_bytes(b"")
    (p_svc_ctr / "cmdline").write_bytes(b"copilot\0")
    (p_svc_ctr / "ns").mkdir()

    def fake_open_with_svc_ctr(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == p_svc_ctr / "environ":
            raise PermissionError(errno.EACCES, "root service-owned container")
        return fake_open(self, *args, **kwargs)

    def fake_readlink_with_svc_ctr(path: Any, *args: Any, **kwargs: Any) -> Any:
        if "/8801/ns/pid" in os.fsdecode(path):
            raise PermissionError(errno.EACCES, "root service-owned container ns/pid")
        return fake_readlink(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open_with_svc_ctr)
    monkeypatch.setattr(os, "readlink", fake_readlink_with_svc_ctr)

    # 4a. Unreadable root-owned service container with bind-mounted footprint MUST fail-closed (retain candidates).
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates

    # 4b. Unreadable ns/pid on the service-owned container MUST mark foreign PID-namespace scan inconclusive.
    inconclusive_ctr, _ns_index_ctr = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_ctr is True

    # 4c. Same service-owned container with `--pid=host` (single NSpid) is still caught by non-daemon comm.
    (p_svc_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8801\n", encoding="utf-8")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates

    # 5. Host updater running under `update-docker.service` (PID 1 is host `/init.scope`, no container sentinel):
    #    must NOT classify itself as containerized, so foreign container detection stays active in both scans.
    (fake_proc / "1").mkdir(exist_ok=True)
    (fake_proc / "1" / "cgroup").write_text("0::/init.scope\n", encoding="utf-8")
    (fake_proc / "self" / "cgroup").write_text("0::/system.slice/update-docker.service\n", encoding="utf-8")
    (fake_proc / "self" / "status").write_text("Name:\tpython3\nUid:\t1001\t1001\t1001\t1001\nNSpid:\t42\n", encoding="utf-8")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates
    inconclusive_host_svc, _ns_index_host_svc = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_host_svc is True

    # 6. Caller itself inside that Podman `--cgroups=disabled --cgroupns=host` container under `podman-demo.service`:
    #    PID 1 shares `podman-demo.service` (or `/run/.containerenv` exists), so siblings are NOT foreign containers.
    (fake_proc / "self" / "cgroup").write_text("0::/system.slice/podman-demo.service\n", encoding="utf-8")
    (fake_proc / "1" / "cgroup").write_text("0::/system.slice/podman-demo.service\n", encoding="utf-8")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == frozenset()
    inconclusive_self, _ns_index_self = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_self is False

    # 6b. With `--pid=host` (PID 1 in `/init.scope`) and `/run/.containerenv` sentinel:
    #     only processes sharing `/proc/self/ns/mnt` are exempted; a distinct sibling container
    #     (unreadable or different `ns/mnt`) MUST still be detected in both scans.
    (fake_proc / "1" / "cgroup").write_text("0::/init.scope\n", encoding="utf-8")
    (fake_proc / "self" / "root" / "run").mkdir(parents=True)
    (fake_proc / "self" / "root" / "run" / ".containerenv").write_text("", encoding="utf-8")
    (fake_proc / "self" / "ns").mkdir(exist_ok=True)

    # Distinct root-owned sibling container (`docker-other.scope`) with different/unreadable ns/mnt & ns/pid.
    p_other_ctr = fake_proc / "8802"
    p_other_ctr.mkdir()
    (p_other_ctr / "cgroup").write_text("0::/system.slice/docker-other9999.scope\n", encoding="utf-8")
    (p_other_ctr / "stat").write_text("8802 (copilot) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 301 0 0\n", encoding="utf-8")
    (p_other_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8802\t1\n", encoding="utf-8")
    (p_other_ctr / "mountinfo").write_text(
        f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    (p_other_ctr / "environ").write_bytes(b"")
    (p_other_ctr / "cmdline").write_bytes(b"copilot\0")
    (p_other_ctr / "ns").mkdir()

    def fake_open_pid_host(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == p_other_ctr / "environ":
            raise PermissionError(errno.EACCES, "distinct sibling container")
        return fake_open_with_svc_ctr(self, *args, **kwargs)

    def fake_readlink_pid_host(path: Any, *args: Any, **kwargs: Any) -> Any:
        text = os.fsdecode(path)
        if "/self/ns/mnt" in text or "/8801/ns/mnt" in text:
            return "mnt:[4026539991]"
        if "/8802/ns/mnt" in text:
            return "mnt:[4026539992]"
        if "/8802/ns/pid" in text:
            raise PermissionError(errno.EACCES, "distinct sibling container ns/pid")
        return fake_readlink_with_svc_ctr(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open_pid_host)
    monkeypatch.setattr(os, "readlink", fake_readlink_pid_host)

    # Distinct sibling container 8802 MUST retain candidates and mark PID-namespace index inconclusive!
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates
    inconclusive_other, _ns_index_other = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_other is True

    # Once sibling container 8802 exits, same-container process 8801 (matching ns/mnt) is exempted in both scans.
    shutil.rmtree(p_other_ctr)
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == frozenset()
    inconclusive_same, _ns_index_same = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_same is False

    # 6c. Host-mounted `/proc`: both caller and same-container peer 8801 have multi-entry NSpid (`len == 2`)
    #     and matching `ns/mnt`; peer 8801 must still be exempted in both scans while deeper nested children stay foreign.
    (fake_proc / "self" / "status").write_text("Name:\tpython3\nUid:\t1001\t1001\t1001\t1001\nNSpid:\t8800\t10\n", encoding="utf-8")
    (p_svc_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8801\t1\n", encoding="utf-8")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == frozenset()
    inconclusive_host_proc, _ns_index_host_proc = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_host_proc is False

    # Deeper nested child PID namespace (`len == 3 > self_nspid_depth == 2`) remains foreign even with matching ns/mnt.
    (p_svc_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8801\t10\t1\n", encoding="utf-8")
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates
    inconclusive_nested, _ns_index_nested = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_nested is True

    # 6d. Outer-container-mounted `/proc`: PID 1 has a container cgroup while caller (`NSpid` len 2)
    #     and a distinct sibling container (`8803`, `NSpid` len 2, different `ns/mnt`) are both visible.
    #     Must NOT enable global self_pid_isolated; distinct sibling 8803 stays protected in both scans.
    (fake_proc / "1" / "cgroup").write_text("0::/system.slice/docker-outer0001.scope\n", encoding="utf-8")
    (fake_proc / "self" / "cgroup").write_text("0::/system.slice/docker-inner0001.scope\n", encoding="utf-8")
    (p_svc_ctr / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8801\t1\n", encoding="utf-8")
    p_outer_sib = fake_proc / "8803"
    p_outer_sib.mkdir()
    (p_outer_sib / "cgroup").write_text("0::/system.slice/docker-inner0002.scope\n", encoding="utf-8")
    (p_outer_sib / "stat").write_text("8803 (copilot) S 1 1 1 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 302 0 0\n", encoding="utf-8")
    (p_outer_sib / "status").write_text("Name:\tcopilot\nUid:\t0\t0\t0\t0\nNSpid:\t8803\t1\n", encoding="utf-8")
    (p_outer_sib / "mountinfo").write_text(
        f"10 1 {dev_id} {output.resolve().as_posix()} /workspace/promoted rw - ext4 /dev/sda rw\n",
        encoding="utf-8",
    )
    (p_outer_sib / "environ").write_bytes(b"")
    (p_outer_sib / "cmdline").write_bytes(b"copilot\0")
    (p_outer_sib / "ns").mkdir()

    def fake_open_outer(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == p_outer_sib / "environ":
            raise PermissionError(errno.EACCES, "outer-proc sibling container")
        return fake_open_pid_host(self, *args, **kwargs)

    def fake_readlink_outer(path: Any, *args: Any, **kwargs: Any) -> Any:
        text = os.fsdecode(path)
        if "/8803/ns/mnt" in text:
            return "mnt:[4026539993]"
        if "/8803/ns/pid" in text:
            raise PermissionError(errno.EACCES, "outer-proc sibling container ns/pid")
        return fake_readlink_pid_host(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fake_open_outer)
    monkeypatch.setattr(os, "readlink", fake_readlink_outer)

    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == candidates
    inconclusive_outer, _ns_index_outer = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_outer is True

    shutil.rmtree(p_outer_sib)
    assert producer_liveness._linux_process_generations(
        output, candidates, proc_root=fake_proc, uid=1001,
    ) == frozenset()
    inconclusive_outer_clean, _ns_index_outer_clean = producer_linux.build_foreign_pid_namespace_index(proc_root=fake_proc)
    assert inconclusive_outer_clean is False




