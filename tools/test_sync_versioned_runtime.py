"""The real runtime fan-out entry point never follows destination links."""

import importlib.util
import os
from pathlib import Path
import stat
import sys
from typing import Any

import pytest


SCRIPT = Path(__file__).resolve().with_name("sync-versioned-runtime.py")
SPEC = importlib.util.spec_from_file_location("sync_runtime_destination_tests", SCRIPT)
assert SPEC and SPEC.loader
sync = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sync)
NAMES = (
    sync.VRT_NAME, *sync.COMPONENT_NAMES,
    sync.DEPENDENCY_POLICY.name, sync.DEPENDENCY_CONFIG.name, *sync.RESOLVER_NAMES,
    *sync.INSTALLER_INSTANCE_NAMES, sync.ARCHIVE_NAME,
)


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    runtime = tmp_path / "libs" / "versioned-runtime"
    engine = tmp_path / "libs" / "installer-engine"
    scripts = tmp_path / "plugins" / "example" / "scripts"
    for directory in (runtime, engine, scripts):
        directory.mkdir(parents=True)
    (scripts / "install.sh").write_text("# fixture\n")
    (scripts.parent / "pyproject.toml").write_text("[project]\nname='example'\n")
    helper = tmp_path / "libs/agent-procutil/src/agent_procutil/_short_runtime_slot.py"
    helper.parent.mkdir(parents=True)
    helper.write_text("canonical _short_runtime_slot.py\n")
    for name in NAMES:
        source = (
            sync.installer_instance_sources(tmp_path)[name]
            if name in sync.INSTALLER_INSTANCE_NAMES
            else (engine if name.startswith("installer_dependency_") else runtime) / name
        )
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(f"canonical {name}\n")
        (scripts / name).write_bytes(source.read_bytes())
    monkeypatch.setattr(sync, "REPO", tmp_path)
    monkeypatch.setattr(sync, "PLUGINS_DIR", tmp_path / "plugins")
    monkeypatch.setattr(sync, "CANONICAL", runtime / sync.VRT_NAME)
    monkeypatch.setattr(sync, "DEPENDENCY_POLICY", engine / sync.DEPENDENCY_POLICY.name)
    monkeypatch.setattr(sync, "DEPENDENCY_CONFIG", engine / sync.DEPENDENCY_CONFIG.name)
    monkeypatch.setattr(sync, "RESOLVER_DIR", runtime)
    monkeypatch.setattr(
        sync, "lifecycle_archive", lambda repo: (runtime / sync.ARCHIVE_NAME).read_bytes(),
    )
    return scripts


@pytest.mark.parametrize("check", [False, True], ids=["sync", "check"])
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("target_state", ["different", "matching", "dangling"])
def test_main_refuses_linked_destinations_without_any_mutation(
    repository: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    check: bool, name: str, target_state: str, native_file_symlink: Any,
) -> None:
    scripts = repository
    destination = scripts / name
    canonical = destination.read_bytes()
    destination.unlink()
    target = scripts.parents[2] / "unrelated"
    if target_state != "dangling":
        target.write_bytes(canonical if target_state == "matching" else b"unrelated bytes\n")
        target.chmod(0o600)
    native_file_symlink(destination, target)
    original_link = os.readlink(destination)
    before = (
        target.read_bytes(), stat.S_IMODE(target.stat().st_mode), target.stat().st_mtime_ns,
    ) if target.exists() else None
    sentinel = next(scripts / item for item in NAMES if item != name)
    sentinel.write_bytes(b"earlier stale destination\n")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), *(["--check"] if check else [])])

    assert sync.main() == 1
    assert "symlink -- refusing" in capsys.readouterr().err
    assert sentinel.read_bytes() == b"earlier stale destination\n"
    assert destination.is_symlink()
    assert os.readlink(destination) == original_link
    if before is None:
        assert not target.exists()
    else:
        assert (
            target.read_bytes(), stat.S_IMODE(target.stat().st_mode), target.stat().st_mtime_ns,
        ) == before


@pytest.mark.parametrize("check", [False, True], ids=["sync", "check"])
def test_main_refuses_linked_destination_ancestor(
    repository: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    check: bool, native_file_symlink: Any,
) -> None:
    scripts = repository
    actual = scripts.with_name("actual-scripts")
    scripts.rename(actual)
    native_file_symlink(scripts, actual, target_is_directory=True)
    before = {path.name: path.read_bytes() for path in actual.iterdir()}
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), *(["--check"] if check else [])])

    assert sync.main() == 1
    assert "symlink -- refusing" in capsys.readouterr().err
    assert scripts.is_symlink()
    assert {path.name: path.read_bytes() for path in actual.iterdir()} == before


def test_main_repairs_ordinary_missing_and_stale_files_and_is_idempotent(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts = repository
    (scripts / sync.VRT_NAME).write_bytes(b"stale runtime\n")
    (scripts / sync.DEPENDENCY_CONFIG.name).unlink()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--check"])
    assert sync.main() == 1
    monkeypatch.setattr(sys, "argv", [str(SCRIPT)])
    assert sync.main() == 0
    assert sync.main() == 0
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--check"])
    assert sync.main() == 0
    for name in NAMES:
        source = (
            sync.installer_instance_sources(sync.REPO)[name]
            if name in sync.INSTALLER_INSTANCE_NAMES else (
                sync.DEPENDENCY_POLICY.parent if name.startswith("installer_dependency_")
                else sync.CANONICAL.parent
            ) / name
        )
        assert (scripts / name).read_bytes() == source.read_bytes()


def test_instance_only_sync_preserves_unrelated_runtime_bytes(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    scripts = repository
    unrelated = scripts / sync.VRT_NAME
    unrelated.write_bytes(b"concurrent runtime edit\n")
    for name in sync.INSTALLER_INSTANCE_NAMES:
        (scripts / name).unlink()
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances"])

    assert sync.main() == 0
    assert unrelated.read_bytes() == b"concurrent runtime edit\n"
    for name, source in sync.installer_instance_sources(sync.REPO).items():
        assert (scripts / name).read_bytes() == source.read_bytes()


def test_instance_only_sync_ships_ps_binding_and_complete_source_to_wsl_payload(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    references = sync.REPO / "plugins" / "wsl-setup" / "skills" / "setting-up-wsl" / "references"
    references.mkdir(parents=True)
    (references / "wsl-keepalive.ps1").write_text("# explicit installer\n")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances"])

    assert sync.main() == 0
    sources = sync.installer_instance_sources(sync.REPO)
    for name in ("daemon_instances.ps1", "installer-instance-reconcile.ps1"):
        assert (references / name).read_bytes() == sources[name].read_bytes()
    assert (references / sync.ARCHIVE_NAME).read_bytes() == sync.lifecycle_archive(sync.REPO)
    assert {path.name for path in references.iterdir()} == {
        "wsl-keepalive.ps1", "daemon_instances.ps1", "installer-instance-reconcile.ps1",
        sync.ARCHIVE_NAME,
    }


def test_native_wheel_fanout_is_not_an_available_build_route(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "argv", [
        str(SCRIPT), "--only-installer-instances", "--native-wheel", str(sync.REPO / "built.whl"),
    ])
    with pytest.raises(SystemExit) as error:
        sync.main()
    assert error.value.code == 2


def test_lifecycle_source_archive_is_deterministic_and_contains_only_python() -> None:
    import io
    import zipfile
    from daemon_lifecycle_assets import lifecycle_archive

    first = lifecycle_archive(SCRIPT.parents[1])
    assert lifecycle_archive(SCRIPT.parents[1]) == first
    with zipfile.ZipFile(io.BytesIO(first)) as archive:
        assert archive.namelist()
        assert all(name.endswith(".py") for name in archive.namelist())
        assert not any("build_native" in name for name in archive.namelist())
        assert "agent_procutil/async_foreground.py" not in archive.namelist()
        assert "agent_procutil/command_pipe.py" not in archive.namelist()
        assert archive.read("agent_procutil/_daemon_instance_linux.py") == (
            SCRIPT.parents[1] / "libs/agent-procutil/src/agent_procutil/_daemon_instance_linux.py"
        ).read_bytes().replace(b"\r\n", b"\n")
        assert archive.read("agent_procutil/_windows_job_types.py") == (
            SCRIPT.parents[1] / "libs/agent-procutil/src/agent_procutil/_windows_job_types.py"
        ).read_bytes().replace(b"\r\n", b"\n")


def test_lifecycle_source_archive_is_independent_of_zlib_implementation(monkeypatch: pytest.MonkeyPatch) -> None:
    import io
    import zipfile
    import zlib
    from daemon_lifecycle_assets import lifecycle_archive

    expected = lifecycle_archive(SCRIPT.parents[1])
    original = zlib.compressobj

    def alternate(_level: int, *args: Any, **kwargs: Any) -> Any:
        return original(0, *args, **kwargs)

    monkeypatch.setattr(zlib, "compressobj", alternate)
    content = lifecycle_archive(SCRIPT.parents[1])
    assert content == expected
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.read("__main__.py")


def test_lifecycle_source_archive_requires_native_accounting_dependency(tmp_path: Path) -> None:
    from daemon_lifecycle_assets import lifecycle_archive

    package = tmp_path / "libs/agent-procutil/src/agent_procutil"
    package.mkdir(parents=True)
    for name in (
        "__init__.py", "daemon_instances.py", "_daemon_instance_cli.py",
        "_daemon_instance_linux.py", "_daemon_instance_clock.py",
        "_daemon_instance_store.py", "_linux_pidfd.py",
    ):
        (package / name).write_bytes(b"# source-only closure fixture\n")
    with pytest.raises(ValueError, match="package is incomplete"):
        lifecycle_archive(tmp_path)
    (package / "_windows_job_types.py").write_bytes(b"# retained native accounting source\n")
    assert lifecycle_archive(tmp_path)


def test_lifecycle_source_archive_is_checkout_line_ending_independent(tmp_path: Path) -> None:
    from daemon_lifecycle_assets import lifecycle_archive

    package = tmp_path / "libs" / "agent-procutil" / "src" / "agent_procutil"
    package.mkdir(parents=True)
    original = SCRIPT.parents[1] / "libs" / "agent-procutil" / "src" / "agent_procutil"
    for source in original.glob("*.py"):
        (package / source.name).write_bytes(source.read_bytes().replace(b"\r\n", b"\n"))
    expected = lifecycle_archive(tmp_path)
    changed = package / "retirement_custody.py"
    content = changed.read_bytes().replace(b"\n", b"\r\n")
    assert b"\r\n" in content
    changed.write_bytes(content)
    assert lifecycle_archive(tmp_path) == expected
    assert changed.read_bytes() == content


@pytest.mark.skipif(os.name == "nt", reason="POSIX source archive custody")
def test_source_archive_publication_repairs_group_writable_bytes(
    repository: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive = repository / sync.ARCHIVE_NAME
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances"])
    original = os.umask(0o002)
    try:
        assert sync.main() == 0
    finally:
        os.umask(original)
    assert stat.S_IMODE(archive.stat().st_mode) == 0o644
    archive.chmod(0o664)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances", "--check"])
    assert sync.main() == 1
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances"])
    assert sync.main() == 0
    assert stat.S_IMODE(archive.stat().st_mode) == 0o644


@pytest.mark.parametrize("linked", [False, True], ids=["ordinary", "redirected"])
def test_package_archive_publishes_the_same_complete_closure(
    repository: Path, monkeypatch: pytest.MonkeyPatch, linked: bool,
) -> None:
    package_archive = (
        sync.REPO / "libs/agent-procutil/src/agent_procutil" / sync.ARCHIVE_NAME
    )
    if linked:
        target = sync.REPO / "foreign-archive"
        target.write_bytes(b"retain foreign input")
        package_archive.symlink_to(target)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "--only-installer-instances"])
    assert sync.main() == (1 if linked else 0)
    if linked:
        assert target.read_bytes() == b"retain foreign input"
    else:
        assert package_archive.read_bytes() == (repository / sync.ARCHIVE_NAME).read_bytes()
