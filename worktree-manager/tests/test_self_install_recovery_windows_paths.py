"""Tests for Windows extended-length (``\\?\\``) path normalization in Manager rollback recovery."""

from __future__ import annotations

import json
import os
from dataclasses import asdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import pytest

from worktree_manager import self_install as si
from worktree_manager import self_install_recovery as recovery
from worktree_manager import self_install_recovery_targets as targets
from worktree_manager._windows_paths import same_extended_path, strip_extended_path

si._runtime_installer()
import runtime_uninstall as removal  # noqa: E402
import versioned_runtime as runtime  # noqa: E402


def _as_extended_windows(path: Path) -> str:
    text = str(path.resolve())
    if text.startswith("\\\\?\\"):
        return text
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def _as_plain_windows(path: Path) -> str:
    return str(strip_extended_path(path.resolve()))


def test_same_extended_path_normalizes_canonical_windows_prefixes() -> None:
    plain = PureWindowsPath(r"C:\Users\alice\.local\bin\worktree-manager.cmd")
    extended = PureWindowsPath(r"\\?\C:\Users\alice\.local\bin\worktree-manager.cmd")
    assert same_extended_path(str(extended), plain)
    assert same_extended_path(str(plain), extended)
    assert same_extended_path(str(extended), extended)
    assert same_extended_path("//?/C:/Users/alice/.local/bin/worktree-manager.cmd", plain)
    # Case-distinct spellings stay fail-closed for case-sensitive Windows directories.
    assert not same_extended_path(r"\\?\C:\Users\ALICE\.local\bin\worktree-manager.cmd", plain)
    assert not same_extended_path(r"C:\Users\ALICE\.local\bin\worktree-manager.cmd", plain)

    unc_plain = PureWindowsPath(r"\\server\share\apps\worktree-manager")
    unc_ext = PureWindowsPath(r"\\?\UNC\server\share\apps\worktree-manager")
    assert same_extended_path(str(unc_ext), unc_plain)
    assert same_extended_path(str(unc_plain), unc_ext)
    assert same_extended_path(r"\\?\unc\server\share\apps\worktree-manager", unc_plain)


@pytest.mark.parametrize(
    ("recorded", "expected"),
    [
        (r"\\?\C:\Users\alice\..\bob\.local\bin\wm.cmd", PureWindowsPath(r"C:\Users\bob\.local\bin\wm.cmd")),
        (r"\\?\D:\Users\alice\.local\bin\wm.cmd", PureWindowsPath(r"C:\Users\alice\.local\bin\wm.cmd")),
        (r"\\?\C:\Users\alice\.local\bin\other.cmd", PureWindowsPath(r"C:\Users\alice\.local\bin\wm.cmd")),
        (r"\\?\C:relative\wm.cmd", PureWindowsPath(r"C:relative\wm.cmd")),
        (r"\\?\GLOBALROOT\Device\HarddiskVolume1\wm.cmd", PureWindowsPath(r"C:\wm.cmd")),
        (r"\\?\Volume{1234}\wm.cmd", PureWindowsPath(r"C:\wm.cmd")),
        (r"\\?\UNC\\server\share\wm.cmd", PureWindowsPath(r"\\server\share\wm.cmd")),
        ("", PureWindowsPath(r"C:\Users\alice\.local\bin\wm.cmd")),
        (None, PureWindowsPath(r"C:\Users\alice\.local\bin\wm.cmd")),
        (123, PureWindowsPath(r"C:\Users\alice\.local\bin\wm.cmd")),
        ("C:\\Users\\alice\x00\\wm.cmd", PureWindowsPath(r"C:\Users\alice\wm.cmd")),
    ],
)
def test_same_extended_path_stays_fail_closed_for_non_equivalent_windows_paths(
    recorded: object,
    expected: PureWindowsPath,
) -> None:
    assert not same_extended_path(recorded, expected)


def test_same_extended_path_preserves_exact_posix_identity() -> None:
    posix_target = PurePosixPath("/home/alice/.local/bin/worktree-manager")
    assert same_extended_path("/home/alice/.local/bin/worktree-manager", posix_target)
    assert not same_extended_path(r"\\?\/home/alice/.local/bin/worktree-manager", posix_target)
    assert strip_extended_path(posix_target) == posix_target


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length rollback journal paths")
def test_load_journal_and_retire_backup_accept_extended_length_windows_paths(
    tmp_path: Path,
) -> None:
    publication = runtime._runtime_component("versioned_runtime_publication")
    root = tmp_path / "root"
    bin_dir = tmp_path / "bin"
    root.mkdir()
    bin_dir.mkdir()
    launcher = bin_dir / "worktree-manager.cmd"
    launcher.write_text("@echo off\r\n", encoding="utf-8")

    original = publication.state_path(launcher)
    assert original is not None
    backup = bin_dir / f".{launcher.name}.{'a' * 32}.rollback"
    os.link(launcher, backup)

    extended_target = _as_extended_windows(launcher)
    plain_target = Path(_as_plain_windows(launcher))
    extended_root = _as_extended_windows(root)
    plain_root = Path(_as_plain_windows(root))

    record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": extended_target,
        "backup": backup.name,
        "original": asdict(original),
        "root": extended_root,
        "generation": "0.20.80-dev1",
    }
    recovery._write_journal(plain_target, record, publication)

    # Journal records \\?\ target while caller passes plain Path.
    state, loaded = recovery._load_journal(plain_target, publication)
    assert state is not None
    assert loaded["target"] == extended_target

    # Reverse direction: caller passes \\?\ Path while journal records plain target.
    recovery._journal(plain_target).unlink()
    record["target"] = str(plain_target)
    record["root"] = str(plain_root)
    recovery._write_journal(plain_target, record, publication)
    state_rev, loaded_rev = recovery._load_journal(Path(extended_target), publication)
    assert state_rev is not None
    assert loaded_rev["target"] == str(plain_target)

    # Mismatched target still fails closed even with \\?\ prefix.
    recovery._journal(plain_target).unlink()
    bad_record = {**record, "target": _as_extended_windows(bin_dir / "other.cmd")}
    recovery._write_journal(plain_target, bad_record, publication)
    with pytest.raises(ValueError, match="Invalid Manager frontdoor rollback record"):
        recovery._load_journal(plain_target, publication)

    # _retire_backup accepts \\?\ root against plain root, and rejects another installation root.
    recovery._journal(plain_target).unlink()
    record["target"] = extended_target
    record["root"] = extended_root
    recovery._write_journal(plain_target, record, publication)
    other_root = tmp_path / "other-root"
    other_root.mkdir()
    with pytest.raises(ValueError, match="belongs to another installation"):
        recovery._retire_backup(plain_target, publication, root=other_root, settled=True)

    recovery._retire_backup(plain_target, publication, root=plain_root, settled=True)
    assert not recovery._journal(plain_target).exists()
    assert not backup.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length rollback journal paths")
def test_pending_installation_local_bindings_and_frontdoor_proof_accept_extended_root(
    tmp_path: Path,
) -> None:
    publication = runtime._runtime_component("versioned_runtime_publication")
    root = tmp_path / "apps" / "worktree-manager"
    shared_bin = tmp_path / "local-bin"
    local_bin_dir = root / "bin"
    local_bin_dir.mkdir(parents=True)
    shared_bin.mkdir(parents=True)
    plain_root = Path(_as_plain_windows(root))
    extended_root = _as_extended_windows(root)

    shared_launcher = shared_bin / "worktree-manager.cmd"
    local_launcher = local_bin_dir / "worktree-manager.cmd"
    shared_launcher.write_text("@echo off\r\n", encoding="utf-8")
    local_launcher.write_text("@echo off\r\n", encoding="utf-8")

    shared_record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": _as_extended_windows(shared_launcher),
        "backup": None,
        "original": None,
        "root": extended_root,
        "generation": "0.20.80-dev1",
    }
    local_record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": _as_plain_windows(local_launcher),
        "backup": None,
        "original": None,
        "root": str(plain_root),
        "generation": "0.20.80-dev1",
    }
    recovery._write_journal(shared_launcher, shared_record, publication)
    recovery._write_journal(local_launcher, local_record, publication)

    bound_root, records = targets.pending_installation(
        plain_root,
        [shared_launcher, local_launcher],
        {plain_root},
        publication,
        load_journal=recovery._load_journal,
        check_parents=recovery.check_provider_registry_parents,
    )
    assert bound_root == plain_root
    assert set(records) == {shared_launcher, local_launcher}

    targets.check_local_journal_bindings(
        plain_root,
        {shared_launcher: records[shared_launcher]},
        records,
        [local_launcher],
        recovery._transaction_binding,
    )

    # Frontdoor proof with \\?\ root matches plain root and still rejects a different root.
    proof_path = plain_root / removal.FRONTDOOR_PROOF
    proof_doc = {
        "schema": removal.FRONTDOOR_SCHEMA,
        "version": 1,
        "root": extended_root,
        "generation": "0.20.80-dev1",
        "frontdoors": {},
    }
    proof_path.write_text(json.dumps(proof_doc), encoding="utf-8")
    _state, proof = removal._read_frontdoor_proof(plain_root, publication)
    assert proof["root"] == extended_root

    other_root = tmp_path / "apps" / "other-manager"
    other_root.mkdir(parents=True)
    (other_root / removal.FRONTDOOR_PROOF).write_text(json.dumps(proof_doc), encoding="utf-8")
    with pytest.raises(ValueError, match="Invalid Manager frontdoor publication proof"):
        removal._read_frontdoor_proof(other_root, publication)


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length rollback journal paths")
def test_retire_backup_unsettled_replacement_resolves_selector_disposition_with_extended_root(
    tmp_path: Path,
) -> None:
    """Interrupted replacement recovery with settled=False must resolve selector
    disposition when the journal carries \\?\\ paths and recovery passes plain paths."""
    publication = runtime._runtime_component("versioned_runtime_publication")
    root = tmp_path / "apps" / "worktree-manager"
    bin_dir = tmp_path / "local-bin"
    root.mkdir(parents=True)
    bin_dir.mkdir(parents=True)
    plain_root = Path(_as_plain_windows(root))
    extended_root = _as_extended_windows(root)

    (plain_root / "current-version").write_bytes(b"0.20.79-dev1\n")
    (plain_root / "last-known-good").write_bytes(b"0.20.79-dev1\n")
    selectors_before = {
        name: asdict(publication.state_path(plain_root / name))
        for name in ("current-version", "last-known-good")
    }

    launcher = bin_dir / "worktree-manager.cmd"
    launcher.write_bytes(b"@echo old\r\n")
    plain_target = Path(_as_plain_windows(launcher))
    original = publication.state_path(plain_target)
    assert original is not None
    backup = bin_dir / f".{launcher.name}.{'b' * 32}.rollback"
    os.link(plain_target, backup)

    # Simulate an interrupted replacement: launcher now holds new content while
    # selectors still point to the prior generation.
    plain_target.unlink()
    plain_target.write_bytes(b"@echo new\r\n")
    replacement = publication.state_path(plain_target)
    assert replacement is not None

    record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": _as_extended_windows(plain_target),
        "backup": backup.name,
        "original": asdict(original),
        "replacement": asdict(replacement),
        "root": extended_root,
        "generation": "0.20.80-dev1",
        "selectors": selectors_before,
    }
    recovery._write_journal(plain_target, record, publication)

    # Unsettled recovery with plain_root must recognize the extended root in
    # selector_disposition(), roll back to the original backup, and retire the journal.
    recovery._retire_backup(plain_target, publication, root=plain_root, settled=False)
    assert plain_target.read_bytes() == b"@echo old\r\n"
    assert not recovery._journal(plain_target).exists()
    assert not backup.exists()

    # Committed-selector path (commit_only=True, as used by committed-proof restoration)
    # also accepts mixed-prefix roots and still rejects mismatched roots.
    plain_target.write_bytes(b"@echo committed\r\n")
    committed_state = publication.state_path(plain_target)
    assert committed_state is not None
    (plain_root / "current-version").write_bytes(b"0.20.80-dev1\n")
    (plain_root / "last-known-good").write_bytes(b"0.20.80-dev1\n")
    committed_record = {
        **record,
        "replacement": asdict(committed_state),
    }
    from worktree_manager.self_install_selector_recovery import selector_disposition

    assert (
        selector_disposition(
            plain_target,
            plain_root,
            committed_record,
            publication,
            unpublished=False,
            resume_cutover=lambda *_: False,
            commit_only=True,
        )
        == "commit"
    )
    other_root = tmp_path / "apps" / "other-manager"
    other_root.mkdir(parents=True)
    with pytest.raises(ValueError, match="no attributable selector outcome"):
        selector_disposition(
            plain_target,
            other_root,
            committed_record,
            publication,
            unpublished=False,
            resume_cutover=lambda *_: False,
            commit_only=True,
        )


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length rollback journal paths")
@pytest.mark.parametrize("context_extended", [True, False])
@pytest.mark.parametrize("outcome", ["commit", "partial_rollback"])
def test_real_selector_context_and_receipts_settle_across_mixed_extended_prefixes(
    tmp_path: Path,
    context_extended: bool,
    outcome: str,
) -> None:
    """Real publication.create_context/read_context + non-null backups + forward.0.jsonl
    must settle both committed and partially written selector states when context
    paths and caller recovery paths use opposite Windows \\?\\ prefix spellings."""
    import hashlib
    import shutil

    publication = runtime._runtime_component("versioned_runtime_publication")
    root = tmp_path / "apps" / "worktree-manager"
    bin_dir = tmp_path / "local-bin"
    root.mkdir(parents=True)
    bin_dir.mkdir(parents=True)

    plain_root = Path(_as_plain_windows(root))
    extended_root = Path(_as_extended_windows(root))
    ctx_root = extended_root if context_extended else plain_root
    caller_root = plain_root if context_extended else extended_root

    old_bytes = b"0.20.79-dev1\n"
    new_gen = "0.20.80-dev1"
    new_bytes = (new_gen + "\n").encode("utf-8")
    old_digest = hashlib.sha256(old_bytes).hexdigest()

    for name in ("current-version", "last-known-good"):
        (plain_root / name).write_bytes(old_bytes)
    selectors_before = {
        name: asdict(publication.state_path(plain_root / name))
        for name in ("current-version", "last-known-good")
    }

    context_name = "manager-selection-mixedprefix"
    ctx_workspace = ctx_root / ".installer-inputs" / context_name
    ctx_workspace.mkdir(parents=True)
    bindings: list[list[str]] = []
    for idx, name in enumerate(("current-version", "last-known-good")):
        backup_file = ctx_workspace / f"before.{idx}"
        shutil.copyfile(ctx_root / name, backup_file)
        bindings.append([str(ctx_root / name), str(backup_file), old_digest])
    publication.create_context(ctx_workspace / "context.json", ctx_root, bindings)

    # Create real forward.0.jsonl receipt recording selector writes.
    selector_targets = [ctx_root / "current-version", ctx_root / "last-known-good"]
    receipt = publication.Receipt(ctx_workspace / "forward.0.jsonl", ctx_root, selector_targets, "activate")
    try:
        stage0 = ctx_root / ".current-version.stage"
        with stage0.open("w+b") as stream0:
            stream0.write(new_bytes)
            stream0.flush()
            receipt.created(selector_targets[0], stream0.fileno(), content=new_bytes, phase="forward")
        publication.replace_selector(stage0, selector_targets[0])

        if outcome == "commit":
            stage1 = ctx_root / ".last-known-good.stage"
            with stage1.open("w+b") as stream1:
                stream1.write(new_bytes)
                stream1.flush()
                receipt.created(selector_targets[1], stream1.fileno(), content=new_bytes, phase="forward")
            publication.replace_selector(stage1, selector_targets[1])
            receipt.finish("success")
    finally:
        if not receipt.stream.closed:
            receipt.stream.close()

    launcher = bin_dir / "worktree-manager.cmd"
    launcher.write_bytes(b"@echo old\r\n")
    caller_target = Path(_as_plain_windows(launcher)) if context_extended else Path(_as_extended_windows(launcher))
    ctx_target = Path(_as_extended_windows(launcher)) if context_extended else Path(_as_plain_windows(launcher))
    original = publication.state_path(caller_target)
    assert original is not None
    backup = bin_dir / f".{launcher.name}.{'c' * 32}.rollback"
    os.link(caller_target, backup)
    caller_target.unlink()
    caller_target.write_bytes(b"@echo new\r\n")
    replacement = publication.state_path(caller_target)
    assert replacement is not None

    record: dict[str, Any] = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": str(ctx_target),
        "backup": backup.name,
        "original": asdict(original),
        "replacement": asdict(replacement),
        "root": str(ctx_root),
        "generation": new_gen,
        "selectors": selectors_before,
        "context": context_name,
    }
    recovery._write_journal(caller_target, record, publication)

    recovery._retire_backup(caller_target, publication, root=caller_root, settled=False)
    assert not recovery._journal(caller_target).exists()
    assert not backup.exists()
    if outcome == "commit":
        assert caller_target.read_bytes() == b"@echo new\r\n"
        assert (plain_root / "current-version").read_bytes() == new_bytes
        assert (plain_root / "last-known-good").read_bytes() == new_bytes
    else:
        assert caller_target.read_bytes() == b"@echo old\r\n"
        assert (plain_root / "current-version").read_bytes() == old_bytes
        assert (plain_root / "last-known-good").read_bytes() == old_bytes


def test_pending_installation_does_not_substitute_case_distinct_requested_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-distinct installation roots must never be folded onto the requested
    root under case-preserving comparison (protects Windows case-sensitive dirs)."""
    requested = PureWindowsPath(r"C:\apps\manager")
    recorded_owner = PureWindowsPath(r"C:\apps\Manager")
    target = PureWindowsPath(r"C:\Users\alice\.local\bin\worktree-manager.cmd")
    fake_record = {
        "schema": recovery._ESCROW_SCHEMA,
        "target": str(target),
        "backup": None,
        "original": None,
        "root": str(recorded_owner),
        "generation": "0.20.80-dev1",
    }

    class _FakePath(PureWindowsPath):
        def resolve(self, *, strict: bool = False) -> _FakePath:
            _ = strict
            return self

        def is_dir(self) -> bool:
            return True

        def __eq__(self, other: object) -> bool:
            return isinstance(other, PureWindowsPath) and str(self) == str(other)

        def __hash__(self) -> int:
            return hash(str(self))

    monkeypatch.setattr(targets, "Path", _FakePath)
    fake_requested = _FakePath(str(requested))
    fake_owner = _FakePath(str(recorded_owner))
    fake_target = _FakePath(str(target))
    assert len({fake_requested, fake_owner}) == 2

    # When only the differently-cased requested root is supported, reject the journal.
    with pytest.raises(ValueError, match="unsupported installation root"):
        targets.pending_installation(
            fake_requested,  # type: ignore[arg-type]
            [fake_target],  # type: ignore[list-item]
            {fake_requested},  # type: ignore[arg-type]
            runtime._runtime_component("versioned_runtime_publication"),
            load_journal=lambda _p, _pub: (object(), fake_record),
            check_parents=lambda _p: None,
        )

    # Even if both roots are in supported, preserve the exact recorded owner root
    # rather than substituting fake_requested.
    bound_root, records = targets.pending_installation(
        fake_requested,  # type: ignore[arg-type]
        [fake_target],  # type: ignore[list-item]
        {fake_requested, fake_owner},  # type: ignore[arg-type]
        runtime._runtime_component("versioned_runtime_publication"),
        load_journal=lambda _p, _pub: (object(), fake_record),
        check_parents=lambda _p: None,
    )
    assert str(bound_root) == str(recorded_owner)
    assert str(bound_root) != str(requested)
    assert list(records) == [fake_target]



