"""Explicit collection stays on the executing runtime's qualified owner."""
import argparse
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import python_cache_command as command


def arguments(*values: Any) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    command.add_parser(parser.add_subparsers(dest="action", required=True))
    return parser.parse_args(["collect", *map(str, values)])


def test_missing_capability_refuses_apply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "retained_owner", lambda: SimpleNamespace())
    assert command.run(arguments("--root", tmp_path, "--apply")) == 2
    assert "does not support" in capsys.readouterr().err


def test_contract_reports_old_owner_without_claiming_support(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(command, "retained_owner", lambda: SimpleNamespace())
    assert command.run(arguments("--contract")) == 2
    assert not json.loads(capsys.readouterr().out)["supported"]


@pytest.mark.parametrize("roots", [[], ["--root", "relative"], ["--root", "a", "--root", "b"]])
def test_invalid_root_never_reaches_collection(monkeypatch: pytest.MonkeyPatch, roots: list[str]) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("invalid root reached owner")

    monkeypatch.setattr(command, "retained_owner", lambda: SimpleNamespace(
        PYTHON_CACHE_RECLAMATION_CAPABILITY=command.CAPABILITY, collect_python_cache=unexpected,
    ))
    assert command.run(arguments(*roots)) == 2


def test_explicit_dry_run_default_and_all_budgets_reach_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    calls: list[tuple[Path, dict[str, Any]]] = []

    def collect(root: Path, **options: Any) -> dict[str, Any]:
        calls.append((root, options))
        return {"summary": {}, "pending": True}

    monkeypatch.setattr(command, "retained_owner", lambda: SimpleNamespace(
        PYTHON_CACHE_RECLAMATION_CAPABILITY=command.CAPABILITY, collect_python_cache=collect,
    ))
    assert command.run(arguments("--root", tmp_path, "--drain", "--max-seconds", 42, "--json")) == 0
    assert calls[0][0] == Path(tmp_path)
    assert calls[0][1]["apply"] is False
    assert calls[0][1]["drain"] is True and calls[0][1]["seconds"] == 42
    assert json.loads(capsys.readouterr().out)["pending"]


def test_status_json_reads_only_cached_metadata_without_claiming_zero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_procutil import python_cache_store
    from agent_worktrees import config, python_cache_prune

    root = tmp_path / "runtime"
    cache = tmp_path / "os-cache"
    monkeypatch.setattr(config, "install_dir", lambda: root)
    monkeypatch.setattr(python_cache_store, "user_cache", lambda: cache)
    parser = argparse.ArgumentParser()
    python_cache_prune.add_parsers(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(["python-cache", "status", "--json"])
    assert python_cache_prune.cmd_python_cache(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["observation"] == "not-measured"
    assert "summary" not in result
    assert "collect" in result["inspect_command"] and str(root) in result["inspect_command"]
    assert not cache.exists()


def test_unknown_inventory_is_rendered_as_unknown(capsys: pytest.CaptureFixture[str]) -> None:
    from agent_worktrees import python_cache_diagnostics

    python_cache_diagnostics.render({
        "observation": "cached", "inventory_complete": False, "scan_complete": False,
        "summary": {"measured_bytes": 0, "eligible_bytes": 0, "held_bytes": 0,
                    "unmeasured_prefixes": None},
        "observation_age_seconds": 1, "inspect_command": "cache-tool",
    })
    text = capsys.readouterr().out
    assert "unknown unmeasured prefixes" in text
    assert "None" not in text


def _patch_fixture_cache_base(
    monkeypatch: pytest.MonkeyPatch, cache_base: Path,
) -> None:
    from agent_procutil import python_cache, python_cache_permissions, python_cache_store

    native_base = python_cache_store.native(cache_base)
    normalized_base = Path(python_cache_store.normalized(native_base))
    real_check = python_cache_permissions.check

    def check_within_fixture(
        path: Path, *, private: bool = False, ancestor: bool = False,
    ) -> None:
        if ancestor and not Path(python_cache_store.normalized(path)).is_relative_to(normalized_base):
            return
        real_check(path, private=private, ancestor=ancestor)

    monkeypatch.setattr(python_cache_store, "user_cache", lambda: native_base)
    monkeypatch.setattr(python_cache, "_store", lambda: python_cache_store)
    monkeypatch.setattr(python_cache_permissions, "check", check_within_fixture)


def test_app_footprint_diagnostics_surfaces_legacy_root_without_scanning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    import os
    from agent_procutil import python_cache_status
    from agent_worktrees import config, python_cache_diagnostics

    app_root = tmp_path / ".copilot-extensions" / "apps" / "agent-worktrees"
    legacy_root = tmp_path / ".agent-worktrees"
    cache_base = tmp_path / "os-cache"
    monkeypatch.setattr(config, "install_dir", lambda: app_root)
    monkeypatch.setattr(config, "legacy_install_dir", lambda: legacy_root)
    _patch_fixture_cache_base(monkeypatch, cache_base)

    # 1. Absent legacy cache: legacy_root omitted cleanly even if active snapshot contains a
    # stale/malformed legacy_root key (must never leak into JSON or crash render()).
    python_cache_status.write(app_root, {
        "schema": "agent-procutil.python-cache-reclamation",
        "version": 1,
        "inventory_complete": True,
        "scan_complete": True,
        "summary": {
            "measured_bytes": 0,
            "eligible_bytes": 0,
            "held_bytes": 0,
            "unmeasured_prefixes": 0,
        },
        "reasons": {},
        "legacy_root": {},
    })
    clean = python_cache_diagnostics.report()
    assert "legacy_root" not in clean
    python_cache_diagnostics.render(clean)
    assert "Legacy runtime root" not in capsys.readouterr().out

    # 2. Fake legacy unsealed bytecode backlog present: surfaced via metadata-only probe without
    # scanning cache/python, mutating files, or opening legacy-prefix-status.json.
    unsealed = legacy_root / "cache" / "python" / ("unsealed-" + "a" * 32)
    unsealed.mkdir(parents=True)
    pyc = unsealed / "sample.pyc"
    pyc.write_bytes(b"\x00" * 32)

    def forbid_scandir(*_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("python_cache_diagnostics.report() must not scan cache directories")

    orig_describe = python_cache_status.describe

    def forbid_legacy_snapshot_read(root: Path, *, argv: Any) -> dict[str, Any]:
        if root == legacy_root.absolute():
            pytest.fail("python_cache_diagnostics.report() must not open legacy snapshot file")
        return orig_describe(root, argv=argv)

    monkeypatch.setattr(os, "scandir", forbid_scandir)
    monkeypatch.setattr(python_cache_status, "describe", forbid_legacy_snapshot_read)
    unmeasured = python_cache_diagnostics.report()
    assert "legacy_root" in unmeasured
    legacy_entry = unmeasured["legacy_root"]
    assert legacy_entry["root"] == str(legacy_root.absolute())
    assert legacy_entry["observation"] == "not-measured"
    assert legacy_entry["cache_dir_state"] == "present"
    assert str(legacy_root.absolute()) in legacy_entry["inspect_command"]
    assert "--apply" not in legacy_entry["inspect_command"]
    assert pyc.exists()

    python_cache_diagnostics.render(unmeasured)
    rendered = capsys.readouterr().out
    assert "Legacy runtime root" in rendered
    assert "cache/python present" in rendered
    assert str(legacy_root.absolute()) in rendered

    # 3. Inaccessible legacy cache/python fails closed and surfaces without traversal.
    import sys
    from agent_procutil import python_cache_store

    if sys.platform == "win32":
        orig_win_open = python_cache_diagnostics._probe_windows_open
        target_cache = python_cache_store.normalized(legacy_root / "cache" / "python")

        def deny_win_open(path: Path, *, pin_parent: bool) -> tuple[str, Any, Any]:
            if python_cache_store.normalized(path) == target_cache:
                return "inaccessible", None, None
            return orig_win_open(path, pin_parent=pin_parent)

        monkeypatch.setattr(python_cache_diagnostics, "_probe_windows_open", deny_win_open)
    else:
        orig_open = os.open

        def deny_posix_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            if str(path) == "python":
                raise PermissionError("access denied")
            return orig_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(os, "open", deny_posix_open)
    inaccessible = python_cache_diagnostics.report()
    assert inaccessible["legacy_root"]["cache_dir_state"] == "inaccessible"
    python_cache_diagnostics.render(inaccessible)
    rendered_inaccessible = capsys.readouterr().out
    assert "cache/python inaccessible" in rendered_inaccessible
    if sys.platform == "win32":
        monkeypatch.setattr(python_cache_diagnostics, "_probe_windows_open", orig_win_open)
    else:
        monkeypatch.setattr(os, "open", orig_open)
    monkeypatch.setattr(python_cache_status, "describe", orig_describe)

    # 4. Corrupt active metadata (e.g. out-of-range observed_at raising OverflowError or deep
    # nesting raising RecursionError) degrades to unavailable while preserving legacy_root output.
    status_file = python_cache_store.installation_root(app_root) / "legacy-prefix-status.json"
    status_file.write_text(
        '{"schema":"agent-procutil.python-cache-reclamation","version":1,'
        '"observed_at":' + ("9" * 400) + ',"summary":{"measured_bytes":0,"eligible_bytes":0,'
        '"held_bytes":0,"unmeasured_prefixes":0}}',
        encoding="utf-8",
    )
    corrupt = python_cache_diagnostics.report()
    assert corrupt["observation"] == "unavailable"
    assert corrupt["legacy_root"]["cache_dir_state"] == "present"
    python_cache_diagnostics.render(corrupt)
    rendered_corrupt = capsys.readouterr().out
    assert "Legacy bytecode: unavailable" in rendered_corrupt
    assert "cache/python present" in rendered_corrupt

    status_file.write_text("[" * 5000 + "]" * 5000, encoding="utf-8")
    nested = python_cache_diagnostics.report()
    assert nested["observation"] == "unavailable"
    assert nested["legacy_root"]["cache_dir_state"] == "present"


def test_legacy_cache_state_detects_linked_root_without_traversing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    import sys
    from agent_procutil import python_cache_store
    from agent_worktrees import python_cache_diagnostics

    target = tmp_path / "elsewhere"
    (target / "cache" / "python").mkdir(parents=True)
    legacy = tmp_path / ".agent-worktrees"

    # 1. Symlinked legacy root stops at the root without probing any child.
    try:
        legacy.symlink_to(target, target_is_directory=True)
    except OSError:
        pass
    else:
        assert python_cache_diagnostics._legacy_cache_state(legacy) == "linked"

    # 2. Verify Windows metadata probe pins parent dirs (omitting FILE_SHARE_DELETE),
    # passes FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_BACKUP_SEMANTICS with native
    # extended-length paths, and stops before any child probe on directory reparse points.
    if sys.platform == "win32":
        seen_calls: list[tuple[str, int, int, int]] = []
        fake_root = tmp_path / "reparse-root"
        expected_native = str(python_cache_store.native(fake_root))

        class _Fn:
            def __init__(self, fn: Any) -> None:
                self._fn = fn
                self.argtypes: Any = None
                self.restype: Any = None

            def __call__(self, *args: Any) -> Any:
                return self._fn(*args)

        class _FakeKernel32:
            def __init__(self) -> None:
                self.CreateFileW = _Fn(self._create_file)
                self.GetFileInformationByHandle = _Fn(self._get_info)
                self.CloseHandle = _Fn(self._close)

            def _create_file(
                self, path: str, access: int, share: int, sec: Any, disp: int, flags: int, tmpl: Any,
            ) -> int:
                seen_calls.append((path, access, share, flags))
                if path != expected_native:
                    pytest.fail(f"probed child beneath reparse point: {path}")
                return 42

            def _get_info(self, _handle: int, info_ptr: Any) -> int:
                info_ptr._obj.dwFileAttributes = (
                    python_cache_diagnostics._DIRECTORY_ATTR
                    | python_cache_diagnostics._REPARSE_POINT
                )
                return 1

            def _close(self, _handle: int) -> int:
                return 1

        fake_dll = _FakeKernel32()
        monkeypatch.setattr(ctypes, "WinDLL", lambda *_a, **_kw: fake_dll, raising=False)
        assert python_cache_diagnostics._legacy_cache_state(fake_root) == "linked"
        expected_flags = (
            python_cache_diagnostics._FILE_FLAG_BACKUP_SEMANTICS
            | python_cache_diagnostics._FILE_FLAG_OPEN_REPARSE_POINT
        )
        assert seen_calls == [(
            expected_native,
            python_cache_diagnostics._FILE_READ_ATTRIBUTES,
            python_cache_diagnostics._FILE_SHARE_PIN,
            expected_flags,
        )]


def test_fake_install_policy_reuses_sealed_cache_and_never_mints_unsealed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_procutil import python_cache

    root = tmp_path / "runtime"
    os_cache = tmp_path / "os-cache"
    _patch_fixture_cache_base(monkeypatch, os_cache)

    # Valid completed fake slot reuses one sealed OS-cache namespace (no <root>/cache/python).
    slot = root / "versions" / "1.0.0"
    record = slot / "Lib" / "site-packages" / "fixture.dist-info" / "RECORD"
    record.parent.mkdir(parents=True)
    record.write_text("fixture.py,sha256=" + "A" * 43 + ",12\n", encoding="utf-8")
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": "1.0.0", "completed_at": "2026-12-30T00:00:00Z", "pid": 1,
        "payload_hash": "a" * 64,
    }), encoding="utf-8")

    first = python_cache.policy_arguments(root, runtime=slot)
    second = python_cache.policy_arguments(root, runtime=slot)
    assert first == second and first[0] == "-X" and "unsealed-" not in first[1]
    assert not (root / "cache").exists()

    # Missing or invalid install evidence falls back to -B without minting unsealed-*.
    incomplete = root / "versions" / "1.0.1"
    incomplete.mkdir(parents=True)
    for _ in range(5):
        assert python_cache.policy_arguments(root, runtime=incomplete) == ["-B"]
    assert not (root / "cache").exists()
