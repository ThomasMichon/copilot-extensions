"""Synthetic ownership/parser controls; real installed acceptance is separate."""
from __future__ import annotations

import errno
import json
import hashlib
import os
from pathlib import Path
import py_compile
import shutil
import subprocess
import sys
from collections.abc import Callable
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any, Iterator, TypeVar

import pytest
from agent_procutil import no_window_kwargs
from agent_procutil.owned_process import run_owned

from worktree_manager import self_install as si

SOURCE = Path(__file__).resolve().parents[1]
INSTALLER = SOURCE / "scripts" / "runtime_install.py"
si._runtime_installer()
import runtime_uninstall as removal  # noqa: E402
import versioned_runtime as runtime  # noqa: E402
from installer_dependency_config import native_retained_path  # noqa: E402

T = TypeVar("T")


@pytest.fixture(autouse=True)
def private_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", str(home / "providers"))
    monkeypatch.delenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", raising=False)
    monkeypatch.delenv("WORKTREE_MANAGER_ROOT", raising=False)
    monkeypatch.setattr(sys, "pycache_prefix", None)


def fixture_slot(
    root: Path, version: str = "1.2.3", *, python_source: bool = False, legacy_inventory: bool = False,
) -> Path:
    """Seal real fixture files through the production construction inventory."""
    slot = root / "versions" / version
    with runtime.construction_lease(root, version):
        payload = slot / "payload"
        (payload / "references").mkdir(parents=True)
        (payload / "pyproject.toml").write_text(
            f'[project]\nname="copilot-extensions-worktree-manager"\nversion="{version}"\n',
            encoding="utf-8",
        )
        shutil.copyfile(SOURCE / "references" / "uninstall-contract.json",
                        payload / "references" / "uninstall-contract.json")
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        shutil.copyfile(sys.executable, python)
        if python_source:
            module = slot / "Lib" / "site-packages" / "sample" / "__init__.py"
            module.parent.mkdir(parents=True)
            module.write_text("VALUE = 42\n", encoding="utf-8")
        from worktree_manager.runtime_launchers import legacy_binstubs

        stubs = legacy_binstubs(None) if legacy_inventory else si._expected_binstub_contents(root=root)
        provider = si._expected_control_plane_provider_manifest(root=root)
        removal.seal_inventory(slot, frontdoors=stubs, provider=provider)
        runtime.mark_complete(root, version, payload_hash="a" * 64)
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    (root / "last-known-good").write_text(version + "\n", encoding="utf-8")
    si._complete_slot(slot, slot / "payload", version, root,
                      previous=version, was_current=False, reused=False)
    return slot


def tree_bytes(root: Path) -> dict[str, bytes]:
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob("*") if path.is_file()}


@pytest.mark.parametrize("failed_sink", [False, True])
def test_inventory_progress_follows_verified_entries_before_sealing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_sink: bool,
) -> None:
    slot = tmp_path / "versions" / "1.2.3"
    payload = slot / "payload"
    (payload / "references").mkdir(parents=True)
    (payload / "pyproject.toml").write_text(
        '[project]\nname="copilot-extensions-worktree-manager"\nversion="1.2.3"\n',
        encoding="utf-8",
    )
    shutil.copyfile(SOURCE / "references" / "uninstall-contract.json",
                    payload / "references" / "uninstall-contract.json")
    checked: list[Path] = []
    completed: list[Path] = []
    original = removal._state

    def inspect(path: Path) -> removal.ArtifactState:
        state = original(path)
        checked.append(path)
        return state

    def progress() -> None:
        completed.append(checked[-1])
        assert not (slot / removal.INVENTORY).exists()
        if failed_sink:
            raise OSError("inventory progress failed")

    monkeypatch.setattr(removal, "_state", inspect)
    if failed_sink:
        with pytest.raises(OSError, match="inventory progress failed"):
            removal.seal_inventory(slot, frontdoors={}, provider={}, on_progress=progress)
        assert not (slot / removal.INVENTORY).exists()
    else:
        removal.seal_inventory(slot, frontdoors={}, provider={}, on_progress=progress)
        assert completed == checked[1:]
        record = json.loads((slot / removal.INVENTORY).read_text(encoding="utf-8"))
        assert len(completed) == len(record["entries"])
        assert record["entries"] == removal._tree(slot)
    assert not (slot / runtime.COMPLETE_MARKER).exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy path-length behavior")
def test_inventory_inspects_long_wheel_assets_without_system_long_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = tmp_path / "versions" / ("source-" + "a" * 130)
    directory = slot / ".venv" / "Lib" / "site-packages" / "worktree_manager" / "_runtime_assets"
    while len(str(directory)) < 270:
        directory /= "nested-assets"
    native_directory = Path(native_retained_path(directory))
    native_directory.mkdir(parents=True)
    artifact = directory / "installer_engine_uninstall_controllers.py"
    contents = b"retained operational asset\n"
    Path(native_retained_path(artifact)).write_bytes(contents)
    original_lstat = Path.lstat
    original_open = Path.open
    original_iterdir = Path.iterdir

    def legacy_call(operation: Callable[..., T]) -> Callable[..., T]:
        def call(path: Path, *args: Any, **kwargs: Any) -> T:
            if len(str(path)) >= 260 and not str(path).startswith("\\\\?\\"):
                raise FileNotFoundError("legacy Windows path exceeds MAX_PATH")
            return operation(path, *args, **kwargs)
        return call

    monkeypatch.setattr(Path, "lstat", legacy_call(original_lstat))
    monkeypatch.setattr(Path, "open", legacy_call(original_open))
    monkeypatch.setattr(Path, "iterdir", legacy_call(original_iterdir))
    inventory = removal._tree(slot)
    relative = artifact.relative_to(slot).as_posix()
    assert inventory[relative]["kind"] == "file"
    assert inventory[relative]["digest"] == hashlib.sha256(contents).hexdigest()
    assert all(not name.startswith("\\\\?\\") for name in inventory)
    Path(native_retained_path(artifact)).write_bytes(b"changed")
    assert removal._tree(slot)[relative] != inventory[relative]


def invoke(*args: str | Path, installer: Path = INSTALLER) -> subprocess.CompletedProcess[str]:
    return run_owned(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-B",
         str(installer), *map(str, args)], timeout=15,
    )


@pytest.mark.parametrize("apply", [False, True])
def test_absent_target_never_constructs_or_creates_root(tmp_path: Path, apply: bool) -> None:
    root = tmp_path / "absent"
    result = invoke("--root", root, "--uninstall", "--json", *(["--apply"] if apply else []))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["status"] == "absent"
    assert not root.exists()


@pytest.mark.parametrize("arguments", [
    ["--apply"], ["--uninstall", "--typo"],
    ["--uninstall", "--repair-update"], ["--uninstall", "--recover-for-repair"],
    ["--uninstall", "--", "--version"], ["--uninstall", "update"],
])
def test_strict_parser_refuses_before_construction(tmp_path: Path, arguments: list[str]) -> None:
    root = tmp_path / "absent"
    result = invoke("--root", root, *arguments)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert not root.exists()


@pytest.mark.parametrize("declaration", [
    None,
    dict(removal.CONTRACT, generation=2),
    dict(removal.CONTRACT, supported_callers=[2]),
])
def test_selected_provider_expansion_and_rollback_preserve_legacy_syntax(
    tmp_path: Path, declaration: dict[str, Any] | None,
) -> None:
    provider = tmp_path / "provider"
    scripts = provider / "scripts"
    scripts.mkdir(parents=True)
    for source in (SOURCE / "scripts").glob("*.py"):
        shutil.copyfile(source, scripts / source.name)
    references = provider / "references"
    references.mkdir()
    contract = references / "uninstall-contract.json"
    if declaration is not None:
        contract.write_text(json.dumps(declaration), encoding="utf-8")
    installer = scripts / "runtime_install.py"
    root = tmp_path / "absent"
    legacy = invoke("--describe-recovery", installer=installer)
    assert legacy.returncode == 0, legacy.stderr
    assert json.loads(legacy.stdout)["schema"] == "copilot-extensions.manager-recovery-entry"
    refused = invoke("--root", root, "--uninstall", "--apply", "--json", installer=installer)
    assert refused.returncode == 1, refused.stdout + refused.stderr
    assert json.loads(refused.stdout)["status"] == "refused"
    assert not root.exists()
    contract.write_text(json.dumps(removal.CONTRACT), encoding="utf-8")
    admitted = invoke("--root", root, "--uninstall", "--json", installer=installer)
    assert admitted.returncode == 0, admitted.stderr
    assert json.loads(admitted.stdout)["status"] == "absent"
    contract.unlink()
    rollback = invoke("--root", root, "--uninstall", "--apply", "--json", installer=installer)
    assert rollback.returncode == 1 and not root.exists()
    assert json.loads(rollback.stdout)["status"] == "refused"


def test_preview_and_removal_preserve_durable_bytes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    (root / "config.toml").write_text("[source]\nref='custom'\n", encoding="utf-8")
    (root / "projects.json").write_text('{"retained":true}', encoding="utf-8")
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=False, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert tree_bytes(tmp_path) == before
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists()
    assert not (root / "current-version").exists()
    assert not (root / "last-known-good").exists()
    assert not (root / removal.FRONTDOOR_PROOF).exists()
    assert (root / "config.toml").read_bytes() == before["manager\\config.toml" if os.name == "nt" else "manager/config.toml"]
    assert (root / "projects.json").read_text(encoding="utf-8") == '{"retained":true}'
    assert not si.binstub_present()
    after = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "absent"
    assert tree_bytes(tmp_path) == after


@pytest.mark.skipif(os.name != "nt", reason="Native broker component ownership")
@pytest.mark.parametrize("confirmed", [False, True])
def test_owned_broker_removal_retains_action_until_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], confirmed: bool,
) -> None:
    from agent_procutil import windows_broker_installation as installation
    from agent_procutil import windows_broker_retention as retention
    from agent_procutil import windows_task_broker as broker

    monkeypatch.setattr(removal, "SCRIPTS", INSTALLER.parent)
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    metadata = root / "windows-launch-broker.json"
    metadata.write_text("{}")
    adopted = SimpleNamespace(entrypoint=slot / "broker.py")
    monkeypatch.setattr(installation, "load", lambda path: adopted)
    monkeypatch.setattr(retention, "runtime_component", lambda config, name: runtime)
    calls: list[bool] = []

    def remove(config: SimpleNamespace) -> None:
        assert config is adopted and slot.is_dir()
        assert (root / "current-version").is_file()
        leases = runtime._runtime_component("versioned_runtime_leases")
        with pytest.raises(TimeoutError):
            with leases.batch_removal_custody(root, [slot.name]):
                pytest.fail("broker action generation was not retained")
        calls.append(True)
        if not confirmed:
            raise RuntimeError("native component removal is unconfirmed")
        metadata.unlink()

    monkeypatch.setattr(broker, "uninstall", remove)
    assert removal.uninstall(root, apply=True, as_json=True) == (0 if confirmed else 1)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == ("removed" if confirmed else "refused")
    assert calls == [True]
    assert slot.exists() is not confirmed
    assert metadata.exists() is not confirmed


def test_pending_broker_publication_refuses_before_artifact_withdrawal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    (root / "windows-launch-broker.pending.json").write_text("{}")
    before = tree_bytes(root)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and "installer recovery" in result["reason"]
    assert {name: (root / name).read_bytes() for name in before} == before


@pytest.mark.parametrize("mode", list(py_compile.PycInvalidationMode))
@pytest.mark.parametrize("optimization", [0, 1, 2])
def test_post_construction_bytecode_is_removed_without_resealing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mode: py_compile.PycInvalidationMode, optimization: int,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, python_source=True)
    source = slot / "Lib" / "site-packages" / "sample" / "__init__.py"
    inventory = (slot / removal.INVENTORY).read_bytes()
    compiled = run_owned(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-c",
         "import py_compile,sys; py_compile.compile(sys.argv[1], doraise=True, "
         "invalidation_mode=py_compile.PycInvalidationMode[sys.argv[2]], optimize=int(sys.argv[3]))",
         str(source), mode.name, str(optimization)],
        timeout=15,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    assert list(source.parent.glob("__pycache__/*.pyc"))
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=False, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert tree_bytes(tmp_path) == before
    assert (slot / removal.INVENTORY).read_bytes() == inventory
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists()


def compile_cache(source: Path, **options: Any) -> Path:
    compiled = py_compile.compile(str(source), doraise=True, **options)
    assert compiled is not None
    return Path(compiled)


def test_bytecode_from_another_cpython_tag_is_still_source_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, python_source=True)
    source = slot / "Lib" / "site-packages" / "sample" / "__init__.py"
    cache = compile_cache(source, invalidation_mode=py_compile.PycInvalidationMode.CHECKED_HASH)
    cache.rename(cache.with_name("__init__.cpython-999.pyc"))
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists()


def test_bytecode_change_after_planning_refuses_before_withdrawal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, python_source=True)
    cache = compile_cache(slot / "Lib" / "site-packages" / "sample" / "__init__.py")
    original = removal._remove

    def race(root: Path, plan: dict[str, Any], removed: list[str]) -> None:
        cache.write_bytes(cache.read_bytes() + b"changed")
        original(root, plan, removed)

    monkeypatch.setattr(removal, "_remove", race)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and result["removed"] == []
    assert (root / "current-version").is_file()
    assert cache.read_bytes().endswith(b"changed")


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("state", [None, {}, {"kind": "file"}])
def test_missing_sealed_entry_refuses_before_withdrawal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], apply: bool, state: dict[str, str] | None,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, python_source=True)
    record = json.loads((slot / removal.INVENTORY).read_text(encoding="utf-8"))
    record["entries"]["missing.py"] = state
    (slot / removal.INVENTORY).write_text(json.dumps(record), encoding="utf-8")
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=apply, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and result["removed"] == []
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize("change", [
    "unknown-file", "empty-directory", "unsealed-source", "source-changed",
    "bad-header", "bad-binding", "sealed-cache-changed",
])
def test_added_cache_does_not_hide_unowned_or_changed_artifacts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, python_source=True)
    source = slot / "Lib" / "site-packages" / "sample" / "__init__.py"
    cache = compile_cache(source)
    if change == "unknown-file":
        (cache.parent / "notes.txt").write_bytes(b"retain")
    elif change == "empty-directory":
        (source.parent / "other" / "__pycache__").mkdir(parents=True)
    elif change == "unsealed-source":
        unknown = source.parent / "foreign.py"
        unknown.write_text("VALUE = 1\n", encoding="utf-8")
        py_compile.compile(str(unknown), doraise=True)
    elif change == "source-changed":
        source.write_text("VALUE = 43\n", encoding="utf-8")
    elif change == "bad-header":
        cache.write_bytes(b"not bytecode")
    elif change == "bad-binding":
        data = bytearray(cache.read_bytes())
        data[8] ^= 1
        cache.write_bytes(data)
    else:
        record = json.loads((slot / removal.INVENTORY).read_text(encoding="utf-8"))
        record["entries"] = removal._tree(slot)
        (slot / removal.INVENTORY).write_text(json.dumps(record), encoding="utf-8")
        cache.write_bytes(cache.read_bytes() + b"changed")
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and result["removed"] == []
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize("absolute", [False, True])
def test_cli_normalizes_parent_components_before_ownership_comparison(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, absolute: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.chdir(caller)
    target = (caller if absolute else Path()) / ".." / "manager"
    before = tree_bytes(tmp_path)
    preview = invoke("--root", target, "--uninstall", "--json")
    assert preview.returncode == 0, preview.stdout + preview.stderr
    planned = json.loads(preview.stdout)
    assert planned["status"] == "planned" and planned["root"] == str(root.resolve())
    assert tree_bytes(tmp_path) == before
    applied = invoke("--root", target, "--uninstall", "--apply", "--json")
    assert applied.returncode == 0, applied.stdout + applied.stderr
    removed = json.loads(applied.stdout)
    assert removed["status"] == "removed" and removed["root"] == str(root.resolve())
    assert not slot.exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory symlink")
def test_root_indirection_is_refused_before_canonicalization(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    before = tree_bytes(tmp_path)
    assert removal.uninstall(alias, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and result["removed"] == []
    assert "Indirect removal path" in result["reason"]
    assert tree_bytes(tmp_path) == before


@pytest.mark.parametrize("apply", [False, True])
def test_unreliable_process_enumeration_refuses_without_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], apply: bool,
) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    monkeypatch.setattr(runtime, "_reliable_process_enumeration", lambda: False)
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=apply, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and result["removed"] == []
    assert "process enumeration" in result["reason"]
    assert tree_bytes(tmp_path) == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX file creation modes and umask")
@pytest.mark.parametrize("mask", [0o002, 0o000])
def test_permissive_umask_still_creates_private_removable_inventory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], mask: int,
) -> None:
    root = tmp_path / "manager"
    previous = os.umask(mask)
    try:
        slot = fixture_slot(root)
    finally:
        os.umask(previous)
    assert (slot / removal.INVENTORY).stat().st_mode & 0o777 == 0o600
    assert (root / removal.FRONTDOOR_PROOF).stat().st_mode & 0o777 == 0o600
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=False, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert tree_bytes(tmp_path) == before
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists()


@pytest.mark.parametrize("change", ["artifact", "extra", "inventory", "selector", "frontdoor", "service", "legacy"])
def test_unknown_or_changed_ownership_refuses_without_effects(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], change: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    if change == "artifact":
        next((slot / ("Scripts" if os.name == "nt" else "bin")).iterdir()).write_bytes(b"changed")
    elif change == "extra":
        (slot / "foreign.txt").write_bytes(b"preserve")
    elif change == "inventory":
        (slot / removal.INVENTORY).write_text("{}", encoding="utf-8")
    elif change == "selector":
        (root / "last-known-good").write_text("foreign", encoding="utf-8")
    elif change == "frontdoor":
        stub = si.binstub_present()
        assert stub is not None
        stub.write_bytes(b"foreign")
    elif change == "service":
        (root / "mux-daemon.lock").write_text("{}", encoding="utf-8")
    else:
        (slot / removal.INVENTORY).unlink()
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert tree_bytes(tmp_path) == before


def test_target_interpreter_refuses_before_lock_or_frontdoor_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    before = tree_bytes(tmp_path)
    monkeypatch.setattr(sys, "executable", str(slot / "Scripts" / "python.exe"))
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused"
    assert str(removal.SCRIPTS / "runtime_install.py") in result["reason"]
    assert tree_bytes(tmp_path) == before


def test_legacy_republication_changes_bytes_even_if_the_previous_card_remains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    card = si._control_plane_provider_manifest_path(root=root)
    stale = card.read_bytes()
    old_inventory = json.loads((slot / removal.INVENTORY).read_bytes())

    def historical_uninstall_admits() -> bool:
        # Older uninstallers compare the registration and byte digests, not the physical proof.
        return (
            json.loads(card.read_bytes()) == old_inventory["provider"]
            and all(hashlib.sha256((si.local_bin() / name).read_bytes()).hexdigest() == digest
                   for name, digest in old_inventory["frontdoors"].items())
        )

    assert historical_uninstall_admits()

    def stale_registration(*args: object, **kwargs: object) -> Path:
        raise PermissionError("fixture cannot update provider registration")

    monkeypatch.setattr(si, "_write_control_plane_provider_manifest", stale_registration)
    other = tmp_path / "other-manager"
    fixture_slot(other)
    assert card.read_bytes() == stale
    assert not historical_uninstall_admits()
    assert all(hashlib.sha256((si.local_bin() / name).read_bytes()).hexdigest() != digest
               for name, digest in old_inventory["frontdoors"].items())
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "refused" and "foreign Manager frontdoor" in result["reason"]
    assert tree_bytes(tmp_path) == before
    assert removal.uninstall(other, apply=True, as_json=True) == 0
    assert card.read_bytes() == stale


@pytest.mark.parametrize("changed", [False, True])
def test_uninstall_accepts_root_tag_over_legacy_seal_but_not_changed_identity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], changed: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root, legacy_inventory=True)
    if changed:
        stub = si.local_bin() / si._primary_binstub_name()
        replacement = stub.with_suffix(".replacement")
        replacement.write_bytes(stub.read_bytes())
        replacement.replace(stub)
    assert removal.uninstall(root, apply=True, as_json=True) == int(changed)
    assert json.loads(capsys.readouterr().out)["status"] == ("refused" if changed else "removed")
    assert slot.exists() == changed


@pytest.mark.parametrize("receipt_written", [False, True])
def test_project_settlement_survives_interruption_before_journal_discard(
    tmp_path: Path, receipt_written: bool,
) -> None:
    from worktree_manager import self_install_recovery as recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    token = "a" * 32
    journals = [recovery._journal(si.local_bin() / name) for name in si._expected_binstub_contents(root=root)]
    receipt = tmp_path / "settlement"

    def store(outcome: str) -> None:
        assert all(path.is_file() for path in journals)
        assert all(json.loads(path.read_bytes())["project_attempt"] == token for path in journals)
        receipt.write_text(outcome, encoding="utf-8")

    def interrupted(outcome: str) -> None:
        assert outcome == "published"
        if receipt_written:
            store(outcome)
        raise RuntimeError("publisher interrupted before journal retirement")

    with pytest.raises(RuntimeError, match="publisher interrupted"):
        si._complete_slot(
            slot, slot / "payload", slot.name, root, previous=slot.name, was_current=True, reused=True,
            project_attempt=token, record_settlement=interrupted,
        )
    assert all(path.exists() for path in journals)
    with pytest.raises(ValueError, match="attempted generation or publication"):
        recovery.settle_pending_manager_publication(
            root, recover_generation=slot.name, project_attempt="b" * 32, record_settlement=store,
        )
    assert recovery.settle_pending_manager_publication(
        root, recover_generation=slot.name, project_attempt=token, record_settlement=store,
        settlement_known=receipt_written,
    ) == (slot.name, slot.name)
    assert receipt.read_text() == ("published" if receipt_written else "reconciled")
    assert not any(path.exists() for path in journals)
    assert recovery.settle_pending_manager_publication(
        root, recover_generation=slot.name, project_attempt=token, settlement_known=True,
    ) is None


@pytest.mark.parametrize("replaced", [False, True])
def test_frontdoor_ownership_compares_proofs_across_application_runtime_loads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replaced: bool,
) -> None:
    from runtime_application_install import _load

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    proof = root / removal.FRONTDOOR_PROOF
    proof.unlink()
    publication = runtime._runtime_component("versioned_runtime_publication")
    created = {si.local_bin() / name: publication.state_path(si.local_bin() / name)
               for name in si._expected_binstub_contents(root=root)}
    qualified = _load(SOURCE / "scripts" / "versioned_runtime.py", "_test_application_runtime")
    monkeypatch.setattr(removal, "runtime", qualified)
    if replaced:
        target = next(iter(created))
        replacement = target.with_name("replacement")
        shutil.copy2(target, replacement)
        replacement.replace(target)
        with pytest.raises(ValueError, match="Manager frontdoor changed before ownership was recorded"):
            removal.record_frontdoor_publication(root, slot.name, created)
        assert not proof.exists()
    else:
        removal.record_frontdoor_publication(root, slot.name, created)
        recorded = json.loads(proof.read_bytes())
        assert recorded["generation"] == slot.name
        assert recorded["frontdoors"] == {path.name: vars(state) for path, state in created.items()}


@pytest.mark.parametrize("changed", [False, True])
def test_committed_selector_recovery_restores_only_proven_launcher_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: bool,
) -> None:
    from worktree_manager import self_install_recovery as recovery

    root = tmp_path / "manager"
    prior = fixture_slot(root)
    proof = root / removal.FRONTDOOR_PROOF
    prior_proof = proof.read_bytes()
    incoming = fixture_slot(root, "2.0.0")
    for selector in ("current-version", "last-known-good"):
        (root / selector).write_text(prior.name + "\n", encoding="utf-8")
    proof.write_bytes(prior_proof)
    token = "b" * 32
    outcomes: list[str] = []
    journals = {
        si.local_bin() / name: recovery._journal(si.local_bin() / name)
        for name in si._expected_binstub_contents(root=root)
    }

    def interrupt(*_args: object, **_kwargs: object) -> None:
        assert si.current_version(root) == incoming.name
        assert runtime.read_last_known_good(root) == incoming.name
        assert proof.read_bytes() == prior_proof
        raise RuntimeError("interrupted before recording frontdoor ownership")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(removal, "record_frontdoor_publication", interrupt)
        with pytest.raises(RuntimeError, match="interrupted before recording"):
            si._complete_slot(
                incoming, incoming / "payload", incoming.name, root, previous=prior.name,
                was_current=False, reused=True, project_attempt=token, record_settlement=outcomes.append,
            )
    expected = {path.name: json.loads(journal.read_bytes())["replacement"] for path, journal in journals.items()}
    if changed:
        next(iter(journals)).write_text("another publisher", encoding="utf-8")
        with pytest.raises(ValueError, match="replacement changed"):
            recovery.settle_pending_manager_publication(
                root, recover_generation=incoming.name, project_attempt=token, record_settlement=outcomes.append,
            )
        assert all(path.exists() for path in journals.values())
        assert proof.read_bytes() == prior_proof and not outcomes
        return
    assert recovery.settle_pending_manager_publication(
        root, recover_generation=incoming.name, project_attempt=token, record_settlement=outcomes.append,
    ) == (incoming.name, incoming.name)
    recovered = json.loads(proof.read_bytes())
    assert recovered["generation"] == incoming.name and recovered["frontdoors"] == expected
    assert outcomes == ["reconciled"] and not any(path.exists() for path in journals.values())


@pytest.mark.skipif(os.name == "nt", reason="POSIX breadcrumb mode")
def test_manager_cutover_breadcrumb_is_private_even_with_permissive_umask(tmp_path: Path) -> None:
    from zdd import breadcrumb

    previous = os.umask(0)
    try:
        breadcrumb.write_breadcrumb(tmp_path, state="committed")
    finally:
        os.umask(previous)
    publication = runtime._runtime_component("versioned_runtime_publication")
    state = publication.state_path(breadcrumb.breadcrumb_path(tmp_path), private=True)
    assert state is not None and state.mode & 0o777 == 0o600


@pytest.mark.parametrize("original_present", [True, False])
def test_uncommitted_same_generation_staged_launcher_can_retire_its_journal(
    tmp_path: Path, original_present: bool,
) -> None:
    from worktree_manager import self_install_recovery as recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    target = si.local_bin() / si._primary_binstub_name()
    before = target.read_bytes() if original_present else None
    if not original_present:
        target.unlink()
    candidate = target.with_name(".fixture-staged-launcher")
    publication = runtime._runtime_component("versioned_runtime_publication")
    with runtime._publication_lease(root), publication.target_leases(root, [target]):
        transaction = recovery.FrontdoorTransaction(publication, root, slot.name)
        transaction.retain(target)
        with os.fdopen(publication._created_file(candidate), "wb") as stream:
            stream.write(b"not yet published")
        transaction.record_replacement(target, publication.state_path(candidate))

    assert recovery.settle_pending_manager_publication(root) == (slot.name, slot.name)
    assert (target.read_bytes() if target.exists() else None) == before
    assert not recovery._journal(target).exists()


@pytest.mark.parametrize("failure", ["adoption", "selector", "launcher", "journal"])
def test_project_installer_proves_no_effect_on_prepublication_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    from worktree_manager import self_install_recovery as recovery

    root = tmp_path / "manager"
    incoming = fixture_slot(root, "2.0.0")
    incumbent = fixture_slot(root)
    launchers = [si.local_bin() / name for name in si._expected_binstub_contents(root=root)]
    before = {path: path.read_bytes() for path in launchers}
    outcomes: list[str] = []
    if failure == "journal":
        def fail_journal(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("Manager journal unavailable")

        monkeypatch.setattr(recovery, "_write_journal", fail_journal)

    def verify() -> dict[Path, bytes | None]:
        if failure == "adoption":
            raise RuntimeError("Manager adoption changed")
        if failure == "launcher":
            return {launchers[0]: b"unattributed expectation"}
        return dict(before)

    with pytest.raises((RuntimeError, ValueError), match="Manager .*?(?:changed|unavailable)"):
        si._complete_slot(
            incoming, incoming / "payload", incoming.name, root,
            previous="unexpected" if failure == "selector" else incumbent.name,
            was_current=False, reused=True, before_publish=verify, project_attempt="c" * 32,
            record_settlement=outcomes.append,
        )
    assert outcomes == ["no-effect"] and si.current_version(root) == incumbent.name
    assert {path: path.read_bytes() for path in launchers} == before
    assert not list(si.local_bin().glob("*.manager-rollback.json"))


def test_project_effect_marker_failure_preserves_the_reserved_recovery_preimage(tmp_path: Path) -> None:
    from worktree_manager import self_install_recovery as recovery

    root = tmp_path / "manager"
    incoming = fixture_slot(root, "2.0.0")
    incumbent = fixture_slot(root)
    token = "e" * 32
    outcomes: list[str] = []
    primary = si.local_bin() / next(iter(si._expected_binstub_contents(root=root)))
    journal = recovery._journal(primary)
    original = primary.read_bytes()

    def fail_marker() -> None:
        assert json.loads(journal.read_bytes())["project_attempt"] == token
        assert primary.read_bytes() == original
        raise OSError("effect marker unavailable")

    with pytest.raises(OSError, match="effect marker unavailable"):
        si._complete_slot(
            incoming, incoming / "payload", incoming.name, root,
            previous=incumbent.name, was_current=False, reused=True, project_attempt=token,
            record_settlement=outcomes.append, begin_effects=fail_marker,
            transactional_activation=True, after_activate=lambda _: pytest.fail("startup preceded the effect marker"),
        )
    assert outcomes == [] and journal.is_file() and si.current_version(root) == incumbent.name
    assert recovery.settle_pending_manager_publication(
        root, recover_generation=incoming.name, project_attempt=token, record_settlement=outcomes.append,
    ) == (incumbent.name, incumbent.name)
    assert outcomes == ["reconciled"] and not journal.exists()


@pytest.mark.parametrize("drain", [None, False, True])
def test_ready_cutover_preserves_legacy_breadcrumb_with_unresolved_predecessor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drain: bool | None,
) -> None:
    from worktree_manager import mux_daemon_cutover, mux_footprint_handoff, mux_serving_observation
    from zdd import breadcrumb, routing

    new = routing.Endpoint("127.0.0.1", 46200, 501, "manager", 2, "new-birth")
    old = {"bind": "127.0.0.1", "port": 46199, "pid": 500, "generation": 1}
    directory = mux_daemon_cutover.routing_dir(tmp_path)
    breadcrumb.write_breadcrumb(
        directory, state="committed", old=old, new_pid=new.pid, new_port=new.port,
        new_process_start_time=new.process_start_time, predecessor_drain_requested=drain,
    )
    saved = breadcrumb.breadcrumb_path(directory)
    before = saved.read_bytes()
    monkeypatch.setattr(breadcrumb, "owner_exited", lambda _record: True)
    monkeypatch.setattr(mux_serving_observation, "probe_publication_health", lambda *_: "ready")
    publication = runtime._runtime_component("versioned_runtime_publication")
    assert mux_footprint_handoff.archive_ready_publication(
        tmp_path, new, {"previous": old}, publication, still_owned=lambda: True, authorize=lambda: None,
    ) is (drain is False)
    if drain is False:
        archive, = directory.glob("cutover.manager-settled-*.json")
        assert not saved.exists() and archive.read_bytes() == before
    else:
        assert saved.read_bytes() == before


@pytest.mark.parametrize("problem", ["missing", "root", "generation", "file", "malformed"])
def test_unproven_shared_frontdoors_refuse_without_effects(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], problem: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    proof = root / removal.FRONTDOOR_PROOF
    if problem == "missing":
        proof.unlink()
    elif problem == "malformed":
        proof.write_bytes(b"[" * 1500 + b"0" + b"]" * 1500)
    else:
        record = json.loads(proof.read_bytes())
        if problem == "file":
            record["frontdoors"][si._primary_binstub_name()]["modified"] += 1
        else:
            record[problem] += "-foreign"
        proof.write_text(json.dumps(record), encoding="utf-8")
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert tree_bytes(tmp_path) == before
    if problem == "missing":
        inventory = (slot / removal.INVENTORY).read_bytes()
        si._complete_slot(slot, slot / "payload", slot.name, root,
                          previous=slot.name, was_current=True, reused=True)
        assert (slot / removal.INVENTORY).read_bytes() == inventory
        assert removal.uninstall(root, apply=True, as_json=True) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "removed"


@pytest.mark.parametrize("card_bytes", [None, b"{"])
def test_owned_frontdoors_do_not_require_discovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], card_bytes: bytes | None,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    card = si._control_plane_provider_manifest_path(root=root)
    if card_bytes is None:
        card.unlink()
    else:
        card.write_bytes(card_bytes)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not si.binstub_present() and not slot.exists()
    assert (card.read_bytes() if card.exists() else None) == card_bytes


def _application_slot(root: Path, generation: str, commands: list[str]) -> Path:
    slot = root / "versions" / generation
    with runtime.construction_lease(root, slot.name):
        environment = slot / ".venv"
        libraries = (environment / "Lib" if os.name == "nt" else environment / "lib" / "python3.13")
        packages = libraries / "site-packages"
        distribution = packages / f"copilot_extensions_worktree_manager-{generation}.dist-info"
        distribution.mkdir(parents=True)
        (distribution / "METADATA").write_text(
            f"Name: copilot-extensions-worktree-manager\nVersion: {generation}\n", encoding="utf-8",
        )
        references = packages / "worktree_manager" / "_runtime_assets" / "references"
        references.mkdir(parents=True)
        shutil.copyfile(SOURCE / "references" / "uninstall-contract.json", references / "uninstall-contract.json")
        (slot / "application.json").write_text(json.dumps({
            "name": "worktree-manager", "commands": commands,
        }), encoding="utf-8")
        shutil.copyfile(
            SOURCE.parent / "libs" / "installer-engine" / "runtime_application_binstubs.py",
            slot / "runtime_application_binstubs.py",
        )
        python = environment / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        shutil.copyfile(sys.executable, python)
        stubs = si._expected_binstub_contents(application_slot=slot)
        removal.seal_inventory(slot, frontdoors=stubs, provider=si._expected_control_plane_provider_manifest(root=root))
        runtime.mark_complete(root, slot.name, payload_hash="a" * 64)
    return slot


def test_manager_application_publication_and_removal_bind_only_its_profile_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager-app"
    slot = _application_slot(root, "1.2.3", ["worktree-manager", "worktree-manager-install"])
    stubs = si._expected_binstub_contents(application_slot=slot)
    result = si._complete_slot(slot, slot, slot.name, root, previous=None, was_current=False, reused=False)
    assert {Path(path).name for path in result.binstubs} == set(stubs)
    ownership = json.loads((root / removal.FRONTDOOR_PROOF).read_bytes())
    assert set(ownership["frontdoors"]) == set(stubs)
    local = tree_bytes(root / "bin")
    assert len(local) > len(stubs) and "setup.sh" in local
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists() and all(not (si.local_bin() / name).exists() for name in stubs)
    assert tree_bytes(root / "bin") == local


@pytest.mark.parametrize("replaced", [False, True])
def test_uninstall_carries_only_exact_previously_published_omitted_commands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], replaced: bool,
) -> None:
    root = tmp_path / "manager-app"
    previous = _application_slot(root, "1.2.3", ["worktree-manager", "worktree-manager-install"])
    old_frontdoors = si._complete_slot(previous, previous, previous.name, root, previous=None, was_current=False, reused=False)
    slot = _application_slot(root, "2.0.0", ["worktree-manager"])
    new_frontdoors = si._complete_slot(slot, slot, slot.name, root, previous=previous.name, was_current=False, reused=False)
    omitted = {Path(path) for path in set(old_frontdoors.binstubs) - set(new_frontdoors.binstubs)}
    assert omitted
    if os.name == "nt":
        assert "worktree-manager-install.sh" in {path.name for path in omitted}
    ownership = json.loads((root / removal.FRONTDOOR_PROOF).read_bytes())
    assert set(ownership["omitted"]) == {path.name for path in omitted}
    changed = sorted(omitted)[0]
    if replaced:
        replacement = changed.with_name(".replacement")
        replacement.write_bytes(changed.read_bytes())
        replacement.replace(changed)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert {path for path in omitted if path.exists()} == ({changed} if replaced else set())


def test_refused_launcher_retention_precedes_incoming_startup(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    os.link(stub, stub.with_name("independently-linked"))
    stub.write_bytes(b"modified outside the attributed Manager publication")
    before = tree_bytes(tmp_path)

    def startup(_slot: Path) -> None:
        pytest.fail("unretained incumbent launcher must prevent incoming startup")

    with pytest.raises(ValueError, match="no verified publication identity"):
        si._complete_slot(slot, slot / "payload", slot.name, root, previous=slot.name,
                          was_current=True, reused=True, after_activate=startup, transactional_activation=True)
    observed = tree_bytes(tmp_path)
    assert {name: observed[name] for name in before} == before
    extras = [Path(name) for name in observed.keys() - before.keys()]
    assert {path.name for path in extras} == {"before.0", "before.1", "context.json"}
    assert all(path.parent.parent == Path("manager", ".installer-inputs") for path in extras)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("rewritten", [False, True])
def test_retry_recovers_a_backup_left_before_replacement(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rewritten: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    child = """
import os, sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from worktree_manager.self_install_recovery import FrontdoorTransaction
import versioned_runtime
root, target = map(Path, sys.argv[3:])
publication = versioned_runtime._runtime_component("versioned_runtime_publication")
with publication.target_leases(root, [target]):
    FrontdoorTransaction(publication).retain(target)
    os._exit(17)
"""
    abandoned = run_owned([
        getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-B", "-c", child,
        str(SOURCE / "scripts"), str(SOURCE / "src"), str(root), str(stub),
    ], timeout=15)
    assert abandoned.returncode == 17, abandoned.stdout + abandoned.stderr
    assert stub.lstat().st_nlink == 2
    if rewritten:
        stub.write_bytes(b"rewritten incumbent from an older installer")
    result = si._complete_slot(slot, slot / "payload", slot.name, root,
                               previous=slot.name, was_current=True, reused=True)
    assert result.action == "already-current" and stub.lstat().st_nlink == 1
    assert not list(stub.parent.glob(".*.rollback"))
    assert not list(stub.parent.glob(".*.manager-rollback.json"))
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"


@pytest.mark.parametrize("linked", [False, True])
def test_manager_publication_does_not_require_new_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], linked: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    alias = stub.with_name("unrelated-launcher-link")
    if linked:
        os.link(stub, alias)
    original_bytes = stub.read_bytes()

    def unsupported(source: Path, *_args: object, **_kwargs: object) -> None:
        if linked:
            assert source != stub, "an independently linked launcher must not gain another link"
        raise OSError(errno.ENOTSUP, "fixture filesystem does not support hard links")

    monkeypatch.setattr(os, "link", unsupported)
    result = si._complete_slot(
        slot, slot / "payload", slot.name, root, previous=slot.name,
        was_current=True, reused=True, after_activate=lambda _slot: None, transactional_activation=True,
    )
    assert result.action == "already-current" and stub.lstat().st_ino != before.st_ino
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    if linked:
        assert alias.lstat().st_ino == before.st_ino and alias.read_bytes() == original_bytes


@pytest.mark.parametrize("outcome", [
    "uncommitted", "committed", "ambiguous", "partial", "partial-absent", "retry-absent",
])
def test_retry_settles_interrupted_replacement_even_when_the_retry_fails(
    tmp_path: Path, outcome: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    absent = outcome.endswith("-absent")
    if absent:
        stub.unlink()
    child = """
import hashlib, os, sys
from pathlib import Path
sys.path[:0] = sys.argv[1:3]
from worktree_manager.self_install_recovery import FrontdoorTransaction, publish_frontdoor
import versioned_runtime
root, target = map(Path, sys.argv[3:5])
generation = sys.argv[5]
publication = versioned_runtime._runtime_component("versioned_runtime_publication")
with versioned_runtime._publication_lease(root), publication.target_leases(root, [target]):
    frontdoors = FrontdoorTransaction(publication, root, generation)
    if sys.argv[6].startswith("partial"):
        workspace = root / ".installer-inputs" / "manager-selection-fixture"
        workspace.mkdir(parents=True)
        selectors = [root / "current-version", root / "last-known-good"]
        rows = []
        for index, path in enumerate(selectors):
            body = path.read_bytes()
            backup = workspace / f"before.{index}"
            with os.fdopen(publication._created_file(backup), "wb") as stream:
                stream.write(body)
            rows.append([str(path), str(backup), hashlib.sha256(body).hexdigest()])
        context = workspace / "context.json"
        publication.create_context(context, root, rows)
        frontdoors.bind_selection(context)
    publish_frontdoor(target, "new launcher", publication, publication.replace_selector,
                      frontdoors.created, frontdoors.retain, frontdoors.record_replacement)
    if sys.argv[6] == "retry-absent":
        replacement = target.lstat()
        publish_frontdoor(target, "new launcher", publication, publication.replace_selector,
                          frontdoors.created, frontdoors.retain, frontdoors.record_replacement)
        assert target.lstat().st_ino == replacement.st_ino
    if sys.argv[6] == "committed":
        versioned_runtime._activate(root, generation, link_free=True, ownership_receipt=root / "test-selection.jsonl")
    elif sys.argv[6] == "ambiguous":
        (root / "last-known-good").write_text("another-generation\\n", encoding="utf-8")
    elif sys.argv[6].startswith("partial"):
        receipt = publication.Receipt(workspace / "forward.0.jsonl", root, selectors, "activate")
        staged = workspace / "new-selector"
        body = (generation + "\\n").encode()
        with os.fdopen(publication._created_file(staged), "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
            receipt.created(selectors[0], stream.fileno(), content=body)
        publication.replace_selector(staged, selectors[0])
    os._exit(17)
"""
    abandoned = run_owned([
        getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-B", "-c", child,
        str(SOURCE / "scripts"), str(SOURCE / "src"), str(root), str(stub),
        "2.0.0" if outcome.startswith("partial") else slot.name, outcome,
    ], timeout=15)
    assert abandoned.returncode == 17, abandoned.stdout + abandoned.stderr
    stranded = stub.lstat()
    assert absent or stranded.st_ino != before.st_ino

    def failed_retry(_slot: Path) -> None:
        raise RuntimeError("test retry failed before replacing the launcher")

    error: type[Exception] = ValueError if outcome == "ambiguous" else RuntimeError
    message = "selector outcome is ambiguous" if outcome == "ambiguous" else "test retry failed"
    with pytest.raises(error, match=message):
        si._complete_slot(
            slot, slot / "payload", slot.name, root, previous=slot.name,
            was_current=True, reused=True, after_activate=failed_retry, transactional_activation=True,
        )
    if absent:
        assert not stub.exists()
    else:
        assert stub.lstat().st_ino == (before if outcome in ("partial", "uncommitted") else stranded).st_ino
    if outcome.startswith("partial"):
        assert (root / "current-version").read_text(encoding="utf-8").strip() == slot.name
        assert (root / "last-known-good").read_text(encoding="utf-8").strip() == slot.name
    assert bool(list(stub.parent.glob(".*.rollback"))) == (outcome == "ambiguous")
    assert bool(list(stub.parent.glob(".*.manager-rollback.json"))) == (outcome == "ambiguous")


@pytest.mark.parametrize("cleanup_denied", [False, True])
def test_selector_receipts_outlive_dependent_launcher_journals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cleanup_denied: bool,
) -> None:
    from worktree_manager import self_install_recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    old = stub.lstat()
    journal = self_install_recovery._journal(stub)
    retire = self_install_recovery._retire_backup
    inputs = root / ".installer-inputs"

    def deny_cleanup(path: Path, publication: Any, *, root: Path | None, settled: bool, **options: Any) -> None:
        if path == stub and settled:
            raise PermissionError("test rollback journal cleanup denied")
        retire(path, publication, root=root, settled=settled, **options)

    with monkeypatch.context() as blocked:
        if cleanup_denied:
            blocked.setattr(self_install_recovery, "_retire_backup", deny_cleanup)
        si._complete_slot(
            slot, slot / "payload", slot.name, root,
            previous=slot.name, was_current=True, reused=True,
        )
    committed = stub.lstat()
    assert committed.st_ino != old.st_ino
    assert journal.is_file() == cleanup_denied
    if not cleanup_denied:
        assert not list(inputs.glob("manager-selection-*"))
        return
    record = json.loads(journal.read_bytes())
    workspace = inputs / record["context"]
    assert (workspace / "context.json").is_file()
    assert (workspace / "forward.0.jsonl").is_file()

    def failed_retry(_slot: Path) -> None:
        raise RuntimeError("test retry failed after receipt recovery")

    with pytest.raises(RuntimeError, match="test retry failed after receipt recovery"):
        si._complete_slot(
            slot, slot / "payload", slot.name, root, previous=slot.name,
            was_current=True, reused=True, after_activate=failed_retry, transactional_activation=True,
        )
    assert stub.lstat().st_ino == committed.st_ino
    assert not journal.exists()


@pytest.mark.parametrize("case", ["ready", "unready", "before-first", "different-generation", "historical"])
def test_retry_resumes_an_acknowledged_incoming_manager_without_undoing_its_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from worktree_manager import mux_daemon_cutover, mux_serving_observation, runtime_launchers, self_install_recovery

    root = tmp_path / "manager"
    newer = fixture_slot(root, "2.0.0") if case == "different-generation" else None
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    publication = runtime._runtime_component("versioned_runtime_publication")
    replace = publication.replace_selector
    with runtime._publication_lease(root), publication.target_leases(root, [stub]):
        transaction = self_install_recovery.FrontdoorTransaction(publication, root, slot.name)
        transaction.retain(stub)
        transaction.before_cutover()
        mux_daemon_cutover.publish_route(46201, root=root, pid=os.getpid(), version=slot.name)
        if case != "before-first":
            contents = runtime_launchers.legacy_binstubs(None if case == "historical" else root)
            self_install_recovery.publish_frontdoor(
                stub, contents[stub.name], publication, replace, transaction.created,
                transaction.retain, transaction.record_replacement,
            )
    replacement = stub.lstat()
    monkeypatch.setattr(mux_serving_observation, "observe", lambda _: {
        "state": "unknown" if case == "unready" else "ready", "generation": slot.name,
    })

    def resume() -> si.SelfInstallResult:
        return si._complete_slot(
            slot, slot / "payload", slot.name, root, previous=slot.name, was_current=True, reused=True,
            after_activate=lambda _: pytest.fail("already-acknowledged Manager startup was replayed"),
            transactional_activation=True,
        )

    if newer is not None:
        def activate_new(selected: Path) -> None:
            assert selected == newer
            assert si.current_version(root) == slot.name
            assert stub.lstat().st_ino == replacement.st_ino

        outcome = si._complete_slot(
            newer, newer / "payload", newer.name, root, previous=slot.name,
            was_current=False, reused=True, after_activate=activate_new, transactional_activation=True,
        )
        assert outcome.action == "installed" and si.current_version(root) == newer.name
    elif case != "unready":
        assert resume().action == "already-current"
    else:
        with pytest.raises(ValueError, match="serving custody is unconfirmed"):
            resume()
    if case in ("ready", "unready", "historical"):
        assert stub.lstat().st_ino == replacement.st_ino
    assert self_install_recovery._journal(stub).exists() == (case == "unready")


def test_missing_incumbent_backup_preserves_an_uncommitted_launcher_journal(tmp_path: Path) -> None:
    from worktree_manager import self_install_recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    publication = runtime._runtime_component("versioned_runtime_publication")
    transaction = self_install_recovery.FrontdoorTransaction(publication, root, slot.name)
    with runtime._publication_lease(root), publication.target_leases(root, [stub]):
        self_install_recovery.publish_frontdoor(
            stub, "uncommitted", publication, publication.replace_selector, transaction.created,
            transaction.retain, transaction.record_replacement,
        )
        original = transaction.originals[stub]
        assert original is not None
        original[0].unlink()
    journal = self_install_recovery._journal(stub)
    before = journal.read_bytes()
    with pytest.raises(ValueError, match="backup is missing"):
        si._complete_slot(slot, slot / "payload", slot.name, root, previous=slot.name,
                          was_current=True, reused=True)
    assert journal.read_bytes() == before and stub.read_bytes() == b"uncommitted"


@pytest.mark.parametrize("with_shutdown_record", [False, True])
def test_retry_cold_starts_after_the_exact_persisted_route_owner_exits(
    tmp_path: Path, with_shutdown_record: bool,
) -> None:
    from worktree_manager import mux_daemon_cutover, self_install_recovery
    from zdd import process_exit, routing

    root = tmp_path / "manager"
    next_slot = fixture_slot(root, "2.0.0")
    prior = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    publication = runtime._runtime_component("versioned_runtime_publication")
    with subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-B", "-c",
         "import sys; sys.stdin.buffer.read(1)"],
        stdin=subprocess.PIPE, **no_window_kwargs(),
    ) as process:
        with runtime._publication_lease(root), publication.target_leases(root, [stub]):
            transaction = self_install_recovery.FrontdoorTransaction(publication, root, prior.name)
            transaction.retain(stub)
            transaction.before_cutover()
            endpoint = mux_daemon_cutover.publish_route(46201, root=root, pid=process.pid, version=prior.name)
            self_install_recovery.publish_frontdoor(
                stub, "abandoned incoming launcher", publication, publication.replace_selector,
                transaction.created, transaction.retain, transaction.record_replacement,
            )
        assert process.stdin is not None and endpoint.pid is not None and endpoint.process_start_time
        if with_shutdown_record:
            assert routing.clear_if_owner(mux_daemon_cutover.routing_dir(root), endpoint.pid)
        process.stdin.write(b"x")
        process.stdin.flush()
        assert process.wait(timeout=10) == 0
    assert process_exit.observe_original_exit(endpoint.pid, endpoint.process_start_time)
    if with_shutdown_record:
        with pytest.raises(ValueError, match="do not belong to the attempted generation"):
            self_install_recovery.settle_pending_manager_publication(root, recover_generation=next_slot.name)
        assert self_install_recovery.settle_pending_manager_publication(
            root, recover_generation=prior.name,
        ) == (prior.name, prior.name)
    starts: list[Path] = []

    def cold_start(slot: Path) -> None:
        assert stub.lstat().st_ino == before.st_ino
        assert si.current_version(root) == prior.name
        starts.append(slot)

    result = si._complete_slot(
        next_slot, next_slot / "payload", next_slot.name, root, previous=prior.name,
        was_current=False, reused=True, after_activate=cold_start, transactional_activation=True,
    )
    assert result.action == "installed" and starts == [next_slot]
    assert not self_install_recovery._journal(stub).exists()


@pytest.mark.parametrize("case", [
    "owned", "cold", "healthy-retained", "healthy-orphaned", "healthy-writer", "becomes-ready",
    "foreign-command", "changed-route", "rejected",
])
def test_explicit_repair_recovers_only_the_stranded_incoming_native_daemon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    from worktree_manager import mux_daemon_cutover, mux_footprint_handoff, self_install_recovery
    from work_coalescing_singleton.client import DaemonUnavailable
    from zdd import breadcrumb

    root = tmp_path / "manager"
    prior = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    obsolete_bootstrap = prior / ".runtime-bootstrap" / "runtime_launcher.py"
    launched = tmp_path / "other.py" if case == "foreign-command" else obsolete_bootstrap
    launched.parent.mkdir(exist_ok=True)
    launched.write_text("import sys\nsys.stdin.buffer.read(1)\n", encoding="utf-8")
    publication = runtime._runtime_component("versioned_runtime_publication")
    journal = self_install_recovery._journal(stub)
    reasserted: list[bool] = []

    mux_daemon_cutover.control_token_path(root).write_text("fixture-control", encoding="utf-8")
    health_reads: list[bool] = []
    with_breadcrumb = case in ("healthy-retained", "healthy-orphaned", "healthy-writer")
    breadcrumb_path = breadcrumb.breadcrumb_path(mux_daemon_cutover.routing_dir(root))
    if case in ("healthy-orphaned", "healthy-writer"):
        monkeypatch.setattr(breadcrumb, "owner_exited", lambda _record: True)

    class Client:
        def __init__(self, _address: str, **_options: object) -> None:
            pass

        def health(self) -> dict[str, object]:
            health_reads.append(True)
            if with_breadcrumb or case == "becomes-ready" and reasserted:
                return {"status": "ready", "active": True, "runtime_generation": prior.name,
                        "pid": endpoint.pid, "process_start_time": endpoint.process_start_time}
            if case == "rejected":
                raise DaemonUnavailable("the peer rejected the request")
            raise DaemonUnavailable("no response") from ConnectionRefusedError()

    monkeypatch.setattr(mux_daemon_cutover, "ControlClient", Client)
    with subprocess.Popen(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-B", "-X", "utf8", str(launched),
         "-m", "worktree_manager", "mux-daemon", "run", f"--root={root}",
         *([] if case == "cold" else ["--listen-port=46201", "--passive"])],
        stdin=subprocess.PIPE, **no_window_kwargs(),
    ) as process:
        try:
            with runtime._publication_lease(root), publication.target_leases(root, [stub]):
                transaction = self_install_recovery.FrontdoorTransaction(publication, root, prior.name)
                transaction.retain(stub)
                transaction.before_cutover()
                endpoint = mux_daemon_cutover.publish_route(46201, root=root, pid=process.pid, version=prior.name)
                contents = si._expected_binstub_contents(root=root)[stub.name] if with_breadcrumb else "abandoned incoming launcher"
                self_install_recovery.publish_frontdoor(
                    stub, contents, publication, publication.replace_selector, transaction.created,
                    transaction.retain, transaction.record_replacement,
                )
            crumb = b""
            if with_breadcrumb:
                breadcrumb.write_breadcrumb(
                    mux_daemon_cutover.routing_dir(root), state="committed", new_port=endpoint.port,
                    new_pid=endpoint.pid, new_process_start_time=endpoint.process_start_time,
                    requires_writer_reconciliation=case == "healthy-writer",
                )
                crumb = breadcrumb_path.read_bytes()
            uncertain = journal.read_bytes()
            with pytest.raises(ValueError, match="serving custody is unconfirmed"):
                self_install_recovery.settle_pending_manager_publication(root)
            assert journal.read_bytes() == uncertain and process.poll() is None

            def authorize() -> None:
                reasserted.append(True)
                assert journal.read_bytes() == uncertain
                assert si.current_version(root) == prior.name
                if case == "changed-route":
                    mux_daemon_cutover.publish_route(46202, root=root, pid=process.pid, version=prior.name)

            if case in ("owned", "cold"):
                assert self_install_recovery.settle_pending_manager_publication(
                    root, authorize_cold_takeover=authorize,
                ) == (prior.name, prior.name)
                process.wait(timeout=5)
                assert reasserted == [True] and not journal.exists()
                assert stub.lstat().st_ino == before.st_ino
            elif case == "healthy-orphaned":
                monkeypatch.setattr(
                    mux_footprint_handoff, "_terminate", lambda *_a, **_kw: pytest.fail("unproven process was stopped"),
                )
                assert self_install_recovery.settle_pending_manager_publication(
                    root, authorize_cold_takeover=authorize,
                ) == (prior.name, prior.name)
                archive = list(breadcrumb_path.parent.glob("cutover.manager-settled-*.json"))
                assert len(archive) == 1 and archive[0].read_bytes() == crumb
                assert not breadcrumb_path.exists() and not journal.exists()
                assert process.poll() is None and reasserted == [True]
            else:
                monkeypatch.setattr(
                    mux_footprint_handoff, "_terminate", lambda *_a, **_kw: pytest.fail("unproven process was stopped"),
                )
                message = "Manager is serving" if with_breadcrumb else "serving custody is unconfirmed"
                with pytest.raises(ValueError, match=message):
                    self_install_recovery.settle_pending_manager_publication(root, authorize_cold_takeover=authorize)
                assert reasserted == ([True] if case in ("changed-route", "becomes-ready") else [])
                assert process.poll() is None and journal.read_bytes() == uncertain
                if with_breadcrumb:
                    assert health_reads and breadcrumb_path.read_bytes() == crumb
        finally:
            if process.stdin is not None and process.poll() is None:
                process.stdin.write(b"x")
                process.stdin.flush()
                process.wait(timeout=5)


@pytest.mark.parametrize("changed_route", [False, True])
def test_refused_cutover_reports_rollback_only_if_the_original_route_is_preserved(
    tmp_path: Path, changed_route: bool,
) -> None:
    from worktree_manager import mux_daemon_cutover, self_install_recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    proofs: list[bool] = []

    def refused(_slot: Path) -> None:
        if changed_route:
            mux_daemon_cutover.publish_route(46201, root=root, pid=os.getpid(), version=slot.name)
        raise RuntimeError("cutover refused")

    def proved() -> None:
        assert not self_install_recovery._journal(stub).exists()
        assert stub.lstat().st_ino == before.st_ino
        assert (root / "current-version").read_text(encoding="utf-8").strip() == slot.name
        proofs.append(True)

    with pytest.raises(RuntimeError, match="cutover refused"):
        si._complete_slot(
            slot, slot / "payload", slot.name, root, previous=slot.name, was_current=True,
            reused=True, after_activate=refused, transactional_activation=True, on_rollback=proved,
        )
    assert proofs == ([] if changed_route else [True])
    assert self_install_recovery._journal(stub).exists() is changed_route
    assert stub.lstat().st_ino == before.st_ino


@pytest.mark.parametrize("recycled", [False, True])
def test_stranded_mux_stop_rechecks_native_birth_after_authorizing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recycled: bool,
) -> None:
    from zdd.routing import Endpoint
    from worktree_manager import mux_footprint_handoff as handoff

    root = tmp_path / "manager"
    generation, birth = "2.0.0", "127"
    endpoint = Endpoint("127.0.0.1", 46201, 42, generation, 1, birth)
    launcher = root / "versions" / generation / ".runtime-bootstrap" / "runtime_launcher.py"
    events: list[object] = []
    current = birth
    monkeypatch.setattr(handoff, "process_start_time", lambda _pid: current)
    monkeypatch.setattr(handoff, "_command_line", lambda *_args, **_kwargs: [
        sys.executable, "-I", "-S", "-B", "-X", "utf8", str(launcher),
        "-m", "worktree_manager", "mux-daemon", "run", f"--root={root}",
    ])

    def authorize() -> None:
        nonlocal current
        events.append("authorized")
        if recycled:
            current = "128"

    def terminate(pid: int, expected: str, *, exit_timeout: float) -> dict[str, bool]:
        events.append((pid, expected, exit_timeout))
        return {"identity_verified": True, "exit_confirmed": True}

    monkeypatch.setattr(handoff, "_terminate", terminate)
    assert handoff.stop_unready_publication_daemon(root, endpoint, can_stop=lambda: True, authorize=authorize) is not recycled
    assert events[:1] == ["authorized"]
    assert events[1:] == ([] if recycled else [(42, birth, 5.0)])


def test_resumed_launcher_journals_keep_one_binding_across_selector_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import mux_daemon_cutover, mux_serving_observation, self_install_recovery as recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    shared = si.local_bin() / si._primary_binstub_name()
    local = root / "bin" / "setup.cmd"
    local.parent.mkdir()
    local.write_text("original setup", encoding="utf-8")
    targets = [shared, local]
    publication = runtime._runtime_component("versioned_runtime_publication")
    original_context = root / ".installer-inputs" / "manager-selection-original" / "context.json"
    new_context = root / ".installer-inputs" / "manager-selection-retry" / "context.json"
    monkeypatch.setattr(mux_serving_observation, "observe", lambda _: {"state": "ready", "generation": slot.name})
    with runtime._publication_lease(root), publication.target_leases(root, targets):
        tx = recovery.FrontdoorTransaction(publication, root, slot.name)
        tx.bind_selection(original_context)
        for path in targets:
            tx.retain(path)
        tx.before_cutover()
        mux_daemon_cutover.publish_route(46201, root=root, pid=os.getpid(), version=slot.name)
        for path in targets:
            recovery.publish_frontdoor(path, "incoming launcher", publication, publication.replace_selector,
                                       tx.created, tx.retain, tx.record_replacement)
            before, record = recovery._load_journal(path, publication)
            record.pop("transaction")
            recovery._write_journal(path, record, publication, before)

        retry = recovery.FrontdoorTransaction(publication, root, slot.name)
        retry.bind_selection(new_context)
        retry.reconcile(targets)
        retry.record_replacement(shared, retry.created[shared])
        _, updated = recovery._load_journal(shared, publication)
        _, unchanged = recovery._load_journal(local, publication)
        assert updated["transaction"] == original_context.parent.name
        assert updated["context"] == new_context.parent.name and unchanged["context"] == original_context.parent.name
    assert recovery.settle_pending_manager_publication(root, slot.name) == (slot.name, slot.name)
    assert all(recovery._journal(path).is_file() for path in targets)


@pytest.mark.parametrize("attributable", [True, False])
def test_application_install_settles_only_an_attributed_prior_root_journal(
    tmp_path: Path, attributable: bool,
) -> None:
    from worktree_manager import self_install_recovery

    home = tmp_path / "home"
    root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    older_root = home / (".worktree-manager" if attributable else "unverified-manager")
    incoming = fixture_slot(root, "2.0.0")
    prior = fixture_slot(older_root)
    stub = si.local_bin() / si._primary_binstub_name()
    original = stub.lstat()
    publication = runtime._runtime_component("versioned_runtime_publication")
    transaction = self_install_recovery.FrontdoorTransaction(publication, older_root, prior.name)
    with runtime._publication_lease(older_root), publication.target_leases(older_root, [stub]):
        self_install_recovery.publish_frontdoor(
            stub, "interrupted prior root launcher", publication, publication.replace_selector,
            transaction.created, transaction.retain, transaction.record_replacement,
        )
    journal = self_install_recovery._journal(stub)
    interrupted = journal.read_bytes()

    def startup(slot: Path) -> None:
        assert slot == incoming
        assert stub.lstat().st_ino == original.st_ino
        assert si.current_version(older_root) == prior.name

    def retry() -> si.SelfInstallResult:
        return si._complete_slot(
            incoming, incoming / "payload", incoming.name, root, previous=incoming.name,
            was_current=True, reused=True, after_activate=startup, transactional_activation=True,
        )

    if attributable:
        assert retry().action == "already-current"
        assert not journal.exists()
    else:
        with pytest.raises(ValueError, match="unsupported installation root"):
            retry()
        assert journal.read_bytes() == interrupted
        assert stub.read_bytes() == b"interrupted prior root launcher"


def test_cross_footprint_retry_after_interrupted_cutover_intent_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import self_install_recovery

    home = tmp_path / "home"
    old_root = home / ".worktree-manager"
    root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    incoming = fixture_slot(root, "2.0.0")
    prior = fixture_slot(old_root)
    local_bin = si.local_bin()
    targets = [local_bin / si._primary_binstub_name(), local_bin / "worktree-manager-install"]
    publication = runtime._runtime_component("versioned_runtime_publication")
    transaction = self_install_recovery.FrontdoorTransaction(publication, old_root, prior.name)
    write = self_install_recovery._write_journal

    def interrupt_second(path: Path, record: dict[str, Any], owner: Any, before: Any = None) -> None:
        if path == targets[1] and "cutover_route" in record:
            raise RuntimeError("fixture interrupted between cutover writes")
        write(path, record, owner, before)

    with runtime._publication_lease(old_root), publication.target_leases(old_root, targets):
        for path in targets:
            transaction.retain(path)
        with monkeypatch.context() as crash:
            crash.setattr(self_install_recovery, "_write_journal", interrupt_second)
            with pytest.raises(RuntimeError, match="between cutover writes"):
                transaction.before_cutover()
    journals = [self_install_recovery._journal(path) for path in targets]
    assert all(json.loads(path.read_bytes())["root"] == str(old_root) for path in journals)
    assert si._complete_slot(
        incoming, incoming / "payload", incoming.name, root, previous=incoming.name,
        was_current=True, reused=True,
    ).action == "already-current"
    assert all(not path.exists() for path in journals)


def test_cross_footprint_recovery_restores_the_prior_apps_root_local_setup(tmp_path: Path) -> None:
    from worktree_manager import self_install_recovery

    home = tmp_path / "home"
    app_root = home / ".copilot-extensions" / "apps" / "worktree-manager"
    legacy_root = home / ".worktree-manager"
    incoming = fixture_slot(legacy_root, "2.0.0")
    current = fixture_slot(app_root)
    (current / "application.json").write_text("{}", encoding="utf-8")
    shutil.copyfile(
        SOURCE.parent / "libs" / "installer-engine" / "runtime_application_binstubs.py",
        current / "runtime_application_binstubs.py",
    )
    root_commands = si._expected_frontdoor_contents(current)
    setup = next(path for path in root_commands if path.parent == app_root / "bin" and path.stem == "setup")
    setup.parent.mkdir(exist_ok=True)
    setup.write_text("original setup")
    before = setup.lstat()
    shared = si.local_bin() / si._primary_binstub_name()
    publication = runtime._runtime_component("versioned_runtime_publication")
    transaction = self_install_recovery.FrontdoorTransaction(publication, app_root, current.name)
    with runtime._publication_lease(app_root), publication.target_leases(app_root, [shared, setup]):
        for path in (shared, setup):
            self_install_recovery.publish_frontdoor(
                path, "interrupted launcher", publication, publication.replace_selector, transaction.created,
                transaction.retain, transaction.record_replacement,
            )
    assert setup.lstat().st_ino != before.st_ino
    result = si._complete_slot(
        incoming, incoming / "payload", incoming.name, legacy_root, previous=incoming.name,
        was_current=True, reused=True,
    )
    assert result.action == "already-current"
    assert setup.lstat().st_ino == before.st_ino and setup.read_text() == "original setup"
    assert not self_install_recovery._journal(setup).exists()


def test_unrelated_root_bin_entries_do_not_gate_manager_installation(tmp_path: Path) -> None:
    root = tmp_path / "manager"
    local = root / "bin"
    local.mkdir(parents=True)
    for index in range(520):
        (local / f"unrelated-{index:03d}").touch()
    unknown = local / ".unrelated.manager-rollback.json"
    unknown.write_text("not a Manager journal", encoding="utf-8")
    selected = fixture_slot(root)
    assert si.current_version(root) == selected.name
    assert len(list(local.iterdir())) == 521
    assert unknown.read_text(encoding="utf-8") == "not a Manager journal"


@pytest.mark.parametrize("shared_state", ["interrupted", "already-restored", "foreign-transaction"])
def test_same_root_recovery_restores_root_local_journals_without_a_complete_incoming_slot(
    tmp_path: Path, shared_state: str,
) -> None:
    from worktree_manager import self_install_recovery

    root = tmp_path / "application"
    prior = fixture_slot(root)
    incoming = root / "versions" / "2.0.0"
    incoming.mkdir()
    setup = root / "bin" / "setup.cmd"
    setup.parent.mkdir()
    setup.write_text("original setup", encoding="utf-8")
    backups = [setup, si.local_bin() / si._primary_binstub_name()]
    publication = runtime._runtime_component("versioned_runtime_publication")
    before = {path: path.read_bytes() for path in backups}
    journals = [self_install_recovery._journal(path) for path in backups]
    with runtime._publication_lease(root), publication.target_leases(root, backups):
        tx = self_install_recovery.FrontdoorTransaction(publication, root, incoming.name)
        for path in reversed(backups):
            if path == setup and shared_state == "foreign-transaction":
                tx = self_install_recovery.FrontdoorTransaction(publication, root, "3.0.0")
            self_install_recovery.publish_frontdoor(
                path, "interrupted launcher", publication, publication.replace_selector, tx.created,
                tx.retain, tx.record_replacement,
            )
        if shared_state == "already-restored":
            self_install_recovery._retire_backup(backups[1], publication, root=root, settled=False)
    assert not runtime.is_complete(root, incoming.name)
    if shared_state == "foreign-transaction":
        with pytest.raises(ValueError, match="different transactions"):
            self_install_recovery.settle_pending_manager_publication(root)
        assert all(path.read_bytes() == b"interrupted launcher" for path in backups)
        assert all(journal.exists() for journal in journals)
    else:
        assert self_install_recovery.settle_pending_manager_publication(root) == (prior.name, prior.name)
        assert all(path.read_bytes() == before[path] for path in backups)
        assert not any(journal.exists() for journal in journals)


def test_unsettled_selector_rollback_keeps_the_launcher_and_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from worktree_manager import self_install_recovery

    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    before = stub.lstat()
    publication = runtime._runtime_component("versioned_runtime_publication")

    def partial(selected_root: Path, version: str, *, ownership_receipt: Path, **_options: object) -> None:
        current = selected_root / "current-version"
        receipt = publication.Receipt(
            ownership_receipt, selected_root, [current, selected_root / "last-known-good"], "activate",
        )
        staged = ownership_receipt.with_name("partial-selector")
        contents = (version + "\n").encode()
        with os.fdopen(publication._created_file(staged), "wb") as stream:
            stream.write(contents)
            stream.flush()
            receipt.created(current, stream.fileno(), content=contents)
        publication.replace_selector(staged, current)
        receipt.finish("error")
        raise OSError("fixture stopped after the first selector")

    def rollback_failed(*_args: object, **_options: object) -> None:
        raise OSError("fixture selector rollback failed")

    monkeypatch.setattr(runtime, "_activate", partial)
    monkeypatch.setattr(publication, "_recover_uncontested_locked", rollback_failed)
    with pytest.raises(OSError, match="selector rollback failed"):
        si._complete_slot(slot, slot / "payload", slot.name, root, previous=slot.name,
                          was_current=True, reused=True)
    journal = json.loads(self_install_recovery._journal(stub).read_bytes())
    assert stub.lstat().st_ino != before.st_ino
    assert (root / ".installer-inputs" / journal["context"] / "forward.0.jsonl").is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows legacy launcher ownership transition")
@pytest.mark.parametrize("matched", [False, True])
def test_only_verified_legacy_incumbent_can_transfer_to_the_new_launcher_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], matched: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    stub = si.local_bin() / si._primary_binstub_name()
    publication = runtime._runtime_component("versioned_runtime_publication")
    original = publication.state_path(stub)
    assert original is not None
    native_owner = publication._windows_owned

    def owner(fd: int) -> bool:
        return os.fstat(fd).st_ino != original.inode and bool(native_owner(fd))

    monkeypatch.setattr(publication, "_windows_owned", owner)
    evidence: dict[Path, bytes | None] = {stub: stub.read_bytes() if matched else b"stale verified bytes"}

    def stale() -> dict[Path, bytes | None]:
        return evidence

    if matched:
        from worktree_manager.runtime_recovery import adoption_publication_verifier

        verify = adoption_publication_verifier(tmp_path / "evidence.json", root, slot, verifier=lambda *_: None)
    else:
        verify = stale

    def republish() -> si.SelfInstallResult:
        return si._complete_slot(
            slot, slot / "payload", slot.name, root,
            previous=slot.name, was_current=True, reused=True, before_publish=verify,
        )

    if not matched:
        with pytest.raises(ValueError, match="verified incumbent changed"):
            republish()
        assert publication.state_path(stub, owned=False) == original
        return
    assert republish().action == "already-current"
    assert publication.state_path(stub).inode != original.inode
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"


def test_uncommitted_publication_restores_the_original_shared_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    before = tree_bytes(tmp_path)

    def refuse(_root: Path, _generation: str, **options: Any) -> None:
        options["before_publish"]()
        raise RuntimeError("selector publication refused")

    monkeypatch.setattr(si._runtime_installer(), "activate", refuse)
    with pytest.raises(RuntimeError, match="selector publication refused"):
        si._complete_slot(slot, slot / "payload", slot.name, root,
                          previous=slot.name, was_current=True, reused=True)
    assert tree_bytes(tmp_path) == before
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"


@pytest.mark.parametrize("deferred", [False, True])
def test_committed_activation_interruption_still_records_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], deferred: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    installer = si._runtime_installer()
    activate = installer.activate

    def interrupt(_root: Path, _generation: str, **options: Any) -> None:
        activate(_root, _generation, **options)
        if deferred:
            raise KeyboardInterrupt

    def startup(_slot: Path) -> None:
        if not deferred:
            raise installer.ActivationStarted(KeyboardInterrupt(), {})

    monkeypatch.setattr(installer, "activate", interrupt)
    with pytest.raises(KeyboardInterrupt):
        si._complete_slot(slot, slot / "payload", slot.name, root, previous=slot.name,
                          was_current=True, reused=True, after_activate=startup, transactional_activation=True)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"


def test_proof_write_failure_does_not_report_committed_install_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    card = si._control_plane_provider_manifest_path(root=root)
    card.unlink()

    def deny(*args: object) -> None:
        raise PermissionError("test proof storage denied")

    monkeypatch.setattr(removal, "_store_frontdoor_proof", deny)
    result = si._complete_slot(slot, slot / "payload", slot.name, root,
                               previous=slot.name, was_current=True, reused=True)
    assert result.action == "already-current" and card.is_file()
    assert "could not record launcher ownership for uninstall" in caplog.text
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"


@pytest.mark.parametrize("proof_kind", ["missing", "damaged", "wrong-generation"])
@pytest.mark.parametrize("read_only_card", [False, True])
def test_removal_without_frontdoors_preserves_invalid_proof_and_treats_the_card_as_advisory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture, proof_kind: str, read_only_card: bool,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    proof = root / removal.FRONTDOOR_PROOF
    invalid = None
    if proof_kind == "missing":
        proof.unlink()
    else:
        document = json.loads(proof.read_bytes())
        invalid = b"{" if proof_kind == "damaged" else json.dumps({**document, "generation": "other"}).encode()
        proof.write_bytes(invalid)
    card = si._control_plane_provider_manifest_path(root=root)
    before = card.read_bytes()
    for name in si._expected_binstub_contents():
        (si.local_bin() / name).unlink()
    if read_only_card:
        unlink = Path.unlink

        def guarded_unlink(path: Path, missing_ok: bool = False) -> None:
            if path == card:
                raise PermissionError("test read-only registry")
            unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", guarded_unlink)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists()
    if invalid is not None:
        assert proof.read_bytes() == invalid
    if read_only_card:
        assert card.read_bytes() == before and "could not clean up provider registration" in caplog.text
    else:
        assert not card.exists()


@pytest.mark.parametrize("directory", ["", "~/providers", "~/provider registrations"])
def test_home_relative_provider_override_matches_installer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], directory: str,
) -> None:
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR", directory)
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    registry = Path(directory).expanduser() if directory else (
        Path(os.environ["USERPROFILE"]) / ".agent-worktrees" / "control-plane-providers.d"
    )
    provider = registry / "worktree-manager.json"
    assert provider.is_file()
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=False, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert tree_bytes(tmp_path) == before
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists() and not provider.exists()


@pytest.mark.parametrize("replacement", ["absent", "file", "inaccessible"])
def test_uninstall_accepts_an_absent_bin_directory_not_an_unverifiable_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], replacement: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    local_bin = si.local_bin()
    original = local_bin.with_name("previous-bin")
    local_bin.rename(original)
    if replacement == "file":
        local_bin.write_text("foreign", encoding="utf-8")
    elif replacement == "inaccessible":
        lstat = Path.lstat

        def guarded_lstat(path: Path) -> os.stat_result:
            if path == local_bin:
                raise PermissionError("test bin directory unavailable")
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", guarded_lstat)
    rc = removal.uninstall(root, apply=True, as_json=True)
    assert rc == (0 if replacement == "absent" else 1)
    assert json.loads(capsys.readouterr().out)["status"] == ("removed" if rc == 0 else "refused")
    assert original.is_dir() and slot.exists() == (rc != 0)


def test_advisory_card_writer_and_removal_hold_the_same_target_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    card = si._control_plane_provider_manifest_path(root=root)
    card.write_text("{", encoding="utf-8")
    publication = runtime._runtime_component("versioned_runtime_publication")
    component = publication.lease_component()
    lease = component._kernel_lease
    card_group = publication.group(root, publication.absolute(card))
    replace, unlink = si._replace_with_retry, Path.unlink
    events: list[str] = []
    locked = False

    @contextmanager
    def observe_lease(directory: Path, group: str, **options: Any) -> Iterator[int]:
        nonlocal locked
        if group != card_group:
            with lease(directory, group, **options) as key:
                yield key
            return
        assert directory == card.parent
        assert options.get("timeout") == 0.1
        with lease(directory, group, **options) as key:
            locked = True
            try:
                yield key
            finally:
                locked = False

    def observe_replace(source: Path, destination: Path) -> None:
        if destination == card:
            assert locked
            events.append("publish")
        replace(source, destination)

    def observe_unlink(path: Path, missing_ok: bool = False) -> None:
        if path == card:
            assert locked and not slot.exists()
            events.append("remove")
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(component, "_kernel_lease", observe_lease)
    monkeypatch.setattr(si, "_replace_with_retry", observe_replace)
    monkeypatch.setattr(Path, "unlink", observe_unlink)
    si._write_control_plane_provider_manifest(root=root)
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert events == ["publish", "remove"]


def test_uninstall_preserves_card_when_the_advisory_lease_is_busy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    card = si._control_plane_provider_manifest_path(root=root)
    publication = runtime._runtime_component("versioned_runtime_publication")
    leases = publication.lease_component()
    acquire = leases._kernel_lease
    card_group = publication.group(root, publication.absolute(card))

    def busy(directory: Path, group: str, **options: Any) -> Any:
        if group == card_group:
            assert options["timeout"] == 0.1 and not slot.exists()
            raise TimeoutError("fixture advisory lease is busy")
        return acquire(directory, group, **options)

    monkeypatch.setattr(leases, "_kernel_lease", busy)
    original = card.read_bytes()
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not slot.exists() and card.read_bytes() == original
    assert "could not clean up provider registration" in caplog.text


@pytest.mark.parametrize("selected", [
    "", " ", "worktree-manager", " worktree-manager ", "different-provider", " different-provider ",
])
def test_provider_selection_preserves_empty_and_foreign_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], selected: str,
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    monkeypatch.setenv("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", selected)
    before = tree_bytes(tmp_path)
    refused = selected.strip() == "different-provider"
    assert removal.uninstall(root, apply=True, as_json=True) == int(refused)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == ("refused" if refused else "removed")
    if refused:
        assert result["removed"] == [] and tree_bytes(tmp_path) == before
    else:
        assert not slot.exists()


def test_settled_daemon_routing_history_is_preserved(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from worktree_manager import mux_daemon_process
    from zdd import routing

    root = tmp_path / "manager"
    fixture_slot(root)
    lease = mux_daemon_process.acquire_daemon_lease(root)
    assert lease is not None
    try:
        directory = root / "mux-daemon-routing"
        routing.publish_active(directory, bind="127.0.0.1", port=45678, pid=os.getpid())
        assert routing.clear_if_owner(directory, pid=os.getpid())
    finally:
        mux_daemon_process.release_daemon_lease(lease)
    before = tree_bytes(directory)
    snapshot = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=False, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "planned"
    assert tree_bytes(tmp_path) == snapshot
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert tree_bytes(directory) == before
    assert (root / "mux-daemon.spawn.lock").is_file()


def test_real_daemon_spawn_lease_refuses_removal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    code = (
        "import importlib.util,pathlib,sys;"
        "spec=importlib.util.spec_from_file_location('locks',sys.argv[1]);"
        "owner=importlib.util.module_from_spec(spec);spec.loader.exec_module(owner);"
        "stream=open(sys.argv[2],'a+b');"
        "assert owner._try_lock_file_once(stream);print('held',flush=True);"
        "sys.stdin.read();owner._unlock_file(stream);stream.close()"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", code,
         str(SOURCE / "src" / "worktree_manager" / "mux_file_lock.py"),
         str(root / "mux-daemon.spawn.lock")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        **no_window_kwargs(),
    ) as child:
        try:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "held"
            assert removal.uninstall(root, apply=True, as_json=True) == 1
            assert json.loads(capsys.readouterr().out)["status"] == "refused"
            assert (root / "current-version").is_file()
        finally:
            child.communicate("", timeout=5)
        assert child.returncode == 0


@pytest.mark.parametrize("kind", ["construction", "retention", "publication"])
def test_real_competing_kernel_custody_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str], kind: str) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    code = (
        "import pathlib,sys;sys.path.insert(0,sys.argv[1]);import versioned_runtime as r;"
        "root=pathlib.Path(sys.argv[2]);kind=sys.argv[3];"
        "lease=r._kernel_lease(root,'selectors' if kind=='publication' else '1.2.3',"
        "kind=kind,shared=False,timeout=0);"
        "lease.__enter__();print('held',flush=True);sys.stdin.read();lease.__exit__(None,None,None)"
    )
    with subprocess.Popen(
        [sys.executable, "-I", "-S", "-B", "-c", code, str(SOURCE / "scripts"), str(root), kind],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        **no_window_kwargs(),
    ) as child:
        try:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "held"
            assert removal.uninstall(root, apply=True, as_json=True) == 1
            assert json.loads(capsys.readouterr().out)["status"] == "refused"
            assert (root / "current-version").read_text(encoding="utf-8").strip() == "1.2.3"
        finally:
            child.communicate("", timeout=5)
        assert child.returncode == 0


def test_partial_failure_is_not_success_or_automatic_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    original = Path.unlink

    def fail(path: Path, missing_ok: bool = False) -> None:
        if path.is_relative_to(slot):
            raise PermissionError("fixture sharing violation")
        original(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", fail)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "incomplete" and result["removed"]
    assert slot.exists() and (slot / removal.INVENTORY).exists()
    assert not (root / "current-version").exists()


def test_new_provider_missing_declaration_has_no_effects(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    external = tmp_path / "external" / "scripts"
    external.mkdir(parents=True)
    monkeypatch.setattr(removal, "SCRIPTS", external)
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert tree_bytes(tmp_path) == before


def test_publication_callback_runs_inside_existing_selector_custody(tmp_path: Path) -> None:
    root = tmp_path / "manager"
    fixture_slot(root)
    called: list[bool] = []

    def publish() -> None:
        with pytest.raises(runtime.RetentionTimeout):
            with runtime._publication_lease(root, timeout=0):
                pytest.fail("frontdoor callback was outside selector custody")
        called.append(True)

    si._runtime_installer().activate(root, "1.2.3", expected="1.2.3", before_publish=publish)
    assert called == [True]


def test_slot_replacement_does_not_inherit_inventory_authority(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "manager"
    slot = fixture_slot(root)
    retired = tmp_path / "retired"
    slot.rename(retired)
    shutil.copytree(retired, slot)
    before = tree_bytes(tmp_path)
    assert removal.uninstall(root, apply=True, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert tree_bytes(tmp_path) == before


def test_batch_removes_distinct_current_and_last_known_good(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "manager"
    previous = fixture_slot(root, "1.2.3")
    selected = fixture_slot(root, "1.2.4")
    (root / "last-known-good").write_text("1.2.3\n", encoding="utf-8")
    assert removal.uninstall(root, apply=True, as_json=True) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "removed"
    assert not previous.exists() and not selected.exists()
    assert not list((root / "versions").iterdir())


def test_missing_root_and_additive_invalid_contract_are_explicit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    result = invoke("--uninstall")
    assert result.returncode == 2
    external = tmp_path / "external"
    scripts = external / "scripts"
    scripts.mkdir(parents=True)
    references = external / "references"
    references.mkdir()
    declaration = dict(removal.CONTRACT, generation=True)
    (references / "uninstall-contract.json").write_text(json.dumps(declaration), encoding="utf-8")
    monkeypatch.setattr(removal, "SCRIPTS", scripts)
    root = tmp_path / "absent"
    assert removal.uninstall(root, apply=False, as_json=True) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "refused"
    assert not root.exists()
