"""Regression tests for Windows S4U explicit TokenUser private directory creation."""

from __future__ import annotations

import ast
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
from typing import Any, BinaryIO, Callable

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
for _src in (
    _REPO_ROOT / "libs" / "installer-engine",
    _REPO_ROOT / "libs" / "versioned-runtime",
    _REPO_ROOT / "libs" / "agent-procutil" / "src",
    _REPO_ROOT / "libs" / "copilot-driver-core" / "src",
    _REPO_ROOT / "libs" / "single-instance-lease" / "src",
    _REPO_ROOT / "libs" / "update-driver" / "src",
    _REPO_ROOT / "libs" / "zdd" / "src",
    _REPO_ROOT / "worktree-manager" / "src",
):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

import installer_dependency_config as dep_config
import versioned_runtime as vrt
import versioned_runtime_construction as vrt_construction
import agent_procutil
from agent_procutil import _daemon_instance_owner as daemon_owner
from agent_procutil import log_rotation
from agent_procutil import scratch as procutil_scratch
from agent_remote_driver.headed import staging as headed_staging
from agent_remote_driver.session_host import host_state as session_host_state
from worktree_manager import private_state as wm_private
from zdd import singleton_state as zdd_singleton_state


def _read_sddl(path: Path) -> str:
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes

    advapi: Any = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    sd = ctypes.c_void_p()
    err = advapi.GetNamedSecurityInfoW(str(path), 1, 0x5, None, None, None, None, ctypes.byref(sd))
    assert err == 0
    ptr = wintypes.LPWSTR()
    try:
        assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 0x5, ctypes.byref(ptr), None)
        try:
            return ptr.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))
    finally:
        kernel.LocalFree(sd)


def _canonical_sddl_sid(user_sid: str) -> str:
    """Resolve Windows SDDL abbreviation (e.g. LA for built-in Administrator -500)."""
    if sys.platform != "win32":
        return user_sid
    import ctypes
    from ctypes import wintypes

    advapi: Any = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    sd = ctypes.c_void_p()
    assert advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        f"O:{user_sid}", 1, ctypes.byref(sd), None,
    )
    ptr = wintypes.LPWSTR()
    try:
        assert advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 0x1, ctypes.byref(ptr), None)
        try:
            text = ptr.value or ""
            return text[2:] if text.startswith("O:") else user_sid
        finally:
            kernel.LocalFree(ctypes.cast(ptr, ctypes.c_void_p))
    finally:
        kernel.LocalFree(sd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_private_retained_root_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = _canonical_sddl_sid(daemon_owner._current_sids(os.getpid())[0])
    created = dep_config.private_retained_root(tmp_path, error_type=RuntimeError, name="helper-pub-1")
    sddl = _read_sddl(created)
    assert sddl.startswith(f"O:{user_sid}D:P"), f"Unexpected SDDL: {sddl}"
    assert f"(A;OICI;FA;;;{user_sid})" in sddl, f"Missing explicit TokenUser ACE: {sddl}"
    assert ";;;OW)" not in sddl, f"Legacy OWNER RIGHTS ACE still present: {sddl}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_worktree_manager_private_state_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = _canonical_sddl_sid(daemon_owner._current_sids(os.getpid())[0])
    state_dir = tmp_path / "wm-private"
    state_dir.mkdir()
    wm_private.protect(state_dir, directory=True)
    sddl = _read_sddl(state_dir)
    assert sddl.startswith(f"O:{user_sid}D:P")
    assert f";;;{user_sid})" in sddl
    assert ";;;OW)" not in sddl
    wm_private.verify_private(state_dir, directory=True)

    state_file = state_dir / "journal.db"
    state_file.write_bytes(b"data")
    wm_private.verify_private(state_file, directory=False, allow_inherited=True)
    wm_private.protect(state_file, directory=False)
    wm_private.verify_private(state_file, directory=False)


def test_worktree_manager_verify_windows_sddl_handles_s4u_sidecar_owner() -> None:
    sid = "S-1-5-21-100-200-300-1001"
    # S4U-created SQLite sidecar with Owner=BUILTIN\Administrators (BA or S-1-5-32-544)
    # is accepted ONLY for allow_inherited files whose inherited DACL grants explicit TokenUser+SYSTEM.
    wm_private._verify_windows_sddl(
        f"O:BAD:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
    )
    wm_private._verify_windows_sddl(
        f"O:S-1-5-32-544D:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
    )
    # Without allow_inherited, Owner=BA is rejected.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            f"O:BAD:P(A;;FA;;;{sid})(A;;FA;;;SY)", sid, directory=False, allow_inherited=False,
        )
    # Owner=BA with legacy OW-only inherited DACL is rejected even with allow_inherited=True.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            "O:BAD:AI(A;ID;FA;;;OW)(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
        )
    # Unrelated/foreign owner (e.g. SY) is rejected even with explicit TokenUser ACE.
    with pytest.raises(OSError):
        wm_private._verify_windows_sddl(
            f"O:SYD:AI(A;ID;FA;;;{sid})(A;ID;FA;;;SY)", sid, directory=False, allow_inherited=True,
        )


@pytest.mark.skipif(sys.platform != "win32", reason="Windows SetFileSecurityW retry test")
def test_windows_private_state_protect_retries_dacl_then_owner_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ctypes
    from types import SimpleNamespace

    target = tmp_path / "journal.db"
    target.write_bytes(b"data")

    def _run_case(outcomes: list[tuple[bool, int]]) -> list[int]:
        calls: list[int] = []
        last_err = [0]

        class _Fn:
            def __init__(self, impl: Any) -> None:
                self._impl = impl
                self.argtypes: Any = None
                self.restype: Any = None

            def __call__(self, *args: Any) -> Any:
                return self._impl(*args)

        def _convert(_sddl: Any, _rev: Any, sd_out: Any, _size: Any) -> bool:
            sd_out._obj.value = 1234
            return True

        def _set_sec(_path: Any, info: int, _sd: Any) -> bool:
            calls.append(info)
            ok, err = outcomes[len(calls) - 1]
            last_err[0] = err
            return ok

        advapi = SimpleNamespace(
            ConvertStringSecurityDescriptorToSecurityDescriptorW=_Fn(_convert),
            SetFileSecurityW=_Fn(_set_sec),
        )
        kernel = SimpleNamespace(LocalFree=_Fn(lambda _ptr: None))
        monkeypatch.setattr(wm_private, "_windows_token_user_sid", lambda: "S-1-5-21-1-2-3-1001")
        monkeypatch.setattr(
            ctypes, "WinDLL",
            lambda name, **_kw: advapi if name == "advapi32" else kernel,
        )
        monkeypatch.setattr(ctypes, "get_last_error", lambda: last_err[0])
        wm_private.protect(target, directory=False)
        return calls

    owner_dacl = (
        wm_private.OWNER_SECURITY_INFORMATION
        | wm_private.DACL_SECURITY_INFORMATION
        | wm_private.PROTECTED_DACL_SECURITY_INFORMATION
    )
    dacl_only = wm_private.DACL_SECURITY_INFORMATION | wm_private.PROTECTED_DACL_SECURITY_INFORMATION
    owner_only = wm_private.OWNER_SECURITY_INFORMATION

    # Case 1: initial OWNER|DACL returns ERROR_ACCESS_DENIED (5) -> DACL-only then OWNER-only succeeds.
    assert _run_case([(False, 5), (True, 0), (True, 0)]) == [owner_dacl, dacl_only, owner_only]

    # Case 2: DACL-only repair step fails -> error propagates without retrying owner.
    with pytest.raises(OSError):
        _run_case([(False, 5), (False, 5)])

    # Case 3: owner-only retry fails after DACL-only succeeds -> fails closed.
    with pytest.raises(OSError):
        _run_case([(False, 5), (True, 0), (False, 5)])


def _assert_explicit_token_user_dir(path: Path, user_sid: str) -> None:
    canonical = _canonical_sddl_sid(user_sid)
    sddl = _read_sddl(path)
    assert sddl.startswith(f"O:{canonical}D:P"), f"Unexpected SDDL on {path}: {sddl}"
    assert f"(A;OICI;FA;;;{canonical})" in sddl, f"Missing explicit TokenUser ACE on {path}: {sddl}"
    assert ";;;OW)" not in sddl, f"Legacy OWNER RIGHTS ACE present on {path}: {sddl}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows daemon log ACL readback")
@pytest.mark.parametrize("open_log", [
    agent_procutil._open_daemon_log, log_rotation.open_append_daemon_log,
])
def test_windows_daemon_log_creation_pins_token_user_and_preserves_existing_acls(
    tmp_path: Path, open_log: Callable[[str], BinaryIO],
) -> None:
    user = daemon_owner._current_sids(os.getpid())[0]
    log = tmp_path / "logs" / "daemon.log"
    with open_log(str(log)) as stream:
        stream.write(b"first\n")

    _assert_explicit_token_user_dir(log.parent, user)
    sid = _canonical_sddl_sid(user)
    file_acl = _read_sddl(log)
    assert file_acl.startswith(f"O:{sid}D:P")
    assert f"(A;;FA;;;{sid})" in file_acl
    assert ";;;OW)" not in file_acl

    existing = tmp_path / "existing"
    existing.mkdir()
    existing_log = existing / log.name
    existing_log.write_bytes(b"first\n")
    before = (_read_sddl(existing), _read_sddl(existing_log))
    with open_log(str(existing_log)) as stream:
        stream.write(b"second\n")
    assert (_read_sddl(existing), _read_sddl(existing_log)) == before
    assert existing_log.read_bytes() == b"first\nsecond\n"


def _assert_explicit_token_user_tree(root: Path, user_sid: str) -> None:
    canonical = _canonical_sddl_sid(user_sid)
    _assert_explicit_token_user_dir(root, canonical)
    for item in root.rglob("*"):
        sddl = _read_sddl(item)
        assert f";;;{canonical})" in sddl, f"Missing explicit TokenUser ACE on {item}: {sddl}"
        assert ";;;OW)" not in sddl, f"Legacy OWNER RIGHTS ACE present on {item}: {sddl}"


def _load_module(name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_publish_source_snapshot_pins_explicit_token_user(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    payload = tmp_path / "payload"
    (payload / "pkg").mkdir(parents=True)
    (payload / "pkg" / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()

    published = vrt_construction.publish_source_snapshot(
        payload, snapshots, "1.0.0", runtime=vrt, verify=lambda _path: None,
    )
    _assert_explicit_token_user_tree(published, user_sid)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_publish_prepared_snapshot_repairs_raw_temp_dir_acl(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    snapshot = snapshots / "1.0.0"

    # Deliberately stage inside a raw TemporaryDirectory (which emits an OW-only DACL
    # on Windows Python 3.13) to prove publish_prepared_snapshot pins and propagates
    # explicit TokenUser ownership/DACL across the entire published tree.
    with tempfile.TemporaryDirectory(prefix=".raw-", dir=snapshots) as raw_temp:
        candidate = Path(raw_temp) / "candidate"
        (candidate / "nested").mkdir(parents=True)
        (candidate / "nested" / "data.txt").write_text("ok\n", encoding="utf-8")
        # Also include a nested protected mkdir(mode=0o700) descendant so we prove
        # protected child DACLs that block parent propagation are repaired too.
        protected_child = candidate / "nested" / "protected-sub"
        protected_child.mkdir(mode=0o700)
        (protected_child / "secret.txt").write_text("protected\n", encoding="utf-8")
        vrt_construction.publish_prepared_snapshot(
            candidate, snapshot, runtime=vrt, verify=lambda _path: None,
        )

    _assert_explicit_token_user_tree(snapshot, user_sid)
    _assert_explicit_token_user_dir(snapshot / "nested" / "protected-sub", user_sid)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_bootstrap_inputs_retain_pins_explicit_token_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    wm_scripts = _REPO_ROOT / "worktree-manager" / "scripts"
    monkeypatch.syspath_prepend(str(wm_scripts))
    bootstrap_inputs = _load_module("_test_bootstrap_inputs_s4u", wm_scripts / "bootstrap_inputs.py")

    source = tmp_path / "source"
    payload = source / "worktree-manager"
    (payload / "src").mkdir(parents=True)
    (payload / "pyproject.toml").write_text(
        '[project]\nname="manager"\nversion="1.0.0"\n', encoding="utf-8",
    )
    (payload / "src" / "module.py").write_text("VALUE = 1\n", encoding="utf-8")
    driver = tmp_path / "driver"

    retained, _share = bootstrap_inputs.retain(payload, driver, include_sdk=False)
    # retained is <driver>/bootstrap-inputs/<hash>/<worktree-manager>; verify the snapshot root.
    snapshot_root = retained.parent
    _assert_explicit_token_user_tree(snapshot_root, user_sid)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_installation_context_runtime_slot_ownership_pins_explicit_token_user(
    tmp_path: Path,
) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]
    ic_mod = _load_module(
        "_test_installation_context_s4u",
        _REPO_ROOT / "libs" / "installation-context" / "installation_context.py",
    )
    staging = tmp_path / ".runtime-slot-stage"
    destination = tmp_path / "1.0.0"
    ic_mod._mkdir_private_slot(staging)
    (staging / "ownership.json").write_text("{}\n", encoding="utf-8")
    ic_mod._rename_directory_no_replace(staging, destination)
    _assert_explicit_token_user_tree(destination, user_sid)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows S4U ACL regression test")
def test_windows_audited_private_dir_helpers_pin_explicit_token_user(tmp_path: Path) -> None:
    user_sid = daemon_owner._current_sids(os.getpid())[0]

    scratch_dir = procutil_scratch.create_labeled_scratch(
        "acl-test", "verify explicit TokenUser ACL", root=tmp_path / "scratch-root",
    )
    _assert_explicit_token_user_tree(scratch_dir, user_sid)

    zdd_dir = tmp_path / "zdd-state"
    zdd_singleton_state._mkdir_private(zdd_dir, parents=True, exist_ok=True)
    _assert_explicit_token_user_dir(zdd_dir, user_sid)

    host_state_file = tmp_path / "host-state" / "state.json"
    session_host_state.write_host_state(host_state_file, {"ok": True})
    _assert_explicit_token_user_dir(host_state_file.parent, user_sid)

    attempt_dir = tmp_path / "headed-attempt"
    staged_ext = headed_staging.stage_extension(attempt_dir)
    _assert_explicit_token_user_dir(attempt_dir, user_sid)
    canonical = _canonical_sddl_sid(user_sid)
    for item in (staged_ext, *staged_ext.rglob("*")):
        sddl = _read_sddl(item)
        assert f";;;{canonical})" in sddl, f"Missing explicit TokenUser ACE on {item}: {sddl}"
        assert ";;;OW)" not in sddl, f"Legacy OWNER RIGHTS ACE present on {item}: {sddl}"


def _is_test_path(rel: Path) -> bool:
    excluded = {
        "tests", "test", "fixtures", "spikes", "promotion_unit_tests",
        "on_demand_tests", "clean-room", "reproducer-lab",
    }
    if excluded.intersection(rel.parts):
        return True
    return rel.name.startswith("test_") or rel.name.endswith("_test.py")


def _windows_s4u_guard_targets() -> list[Path]:
    paths: list[Path] = []
    for base in (
        _REPO_ROOT / "libs",
        _REPO_ROOT / "worktree-manager" / "src",
        _REPO_ROOT / "worktree-manager" / "scripts",
    ):
        for candidate in sorted(base.rglob("*.py")):
            rel = candidate.relative_to(_REPO_ROOT)
            if _is_test_path(rel):
                continue
            rel_posix = rel.as_posix()
            # Pre-promotion snapshots of installer_engine*.py under consumer scripts/ are
            # materialized at promotion time from canonical libs/installer-engine/.
            if rel_posix.startswith((
                "libs/update-driver/scripts/installer_",
                "worktree-manager/scripts/installer_",
            )):
                continue
            if rel_posix.endswith("_linux.py"):
                continue
            paths.append(candidate)
    for synced_name in (
        "versioned_runtime_construction.py",
        "versioned_runtime_identity.py",
        "_installation_context_runtime_slot_ownership.py",
    ):
        for candidate in sorted((_REPO_ROOT / "plugins").rglob(synced_name)):
            if "_runtime_admission" in candidate.parts:
                continue
            paths.append(candidate)
    return sorted(set(paths))


def _posix_guard_kind(test_node: ast.expr) -> str | None:
    src = ast.unparse(test_node)
    if any(tok in src for tok in (
        'os.name != "nt"', "os.name != 'nt'",
        'sys.platform != "win32"', "sys.platform != 'win32'",
        'sys.platform == "linux"', "sys.platform == 'linux'",
        'os.name == "posix"', "os.name == 'posix'",
    )):
        return "posix-if"
    if any(tok in src for tok in (
        'os.name == "nt"', "os.name == 'nt'",
        'sys.platform == "win32"', "sys.platform == 'win32'",
    )):
        return "win-if"
    return None


def _is_unguarded_mkdir_700(call: ast.Call) -> bool:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else (
        func.id if isinstance(func, ast.Name) else ""
    )
    if name not in ("mkdir", "makedirs"):
        return False
    if any(kw.arg == "dir_fd" for kw in call.keywords):
        return False
    for kw in call.keywords:
        if kw.arg == "mode":
            if isinstance(kw.value, ast.Constant) and kw.value.value == 0o700:
                return True
            unparsed = ast.unparse(kw.value)
            if (
                "0o700" in unparsed
                and 'os.name == "nt"' not in unparsed
                and "os.name == 'nt'" not in unparsed
            ):
                return True
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant) and call.args[1].value == 0o700:
        return True
    return False


def _is_staged_publish_call(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr == "publish_prepared_snapshot":
            return "publish_prepared_snapshot"
        if func.attr == "rename":
            return "rename"
        if func.attr == "replace" and isinstance(func.value, ast.Name) and func.value.id == "os":
            return "os.replace"
    elif isinstance(func, ast.Name) and func.id == "publish_prepared_snapshot":
        return "publish_prepared_snapshot"
    return None


def _is_raw_temp_dir_call(call: ast.Call) -> str | None:
    func = call.func
    name = func.attr if isinstance(func, ast.Attribute) else (
        func.id if isinstance(func, ast.Name) else ""
    )
    if name in ("TemporaryDirectory", "mkdtemp"):
        return name
    return None


class _FunctionStagingVisitor(ast.NodeVisitor):
    def __init__(self) -> None:
        self.posix_depth = 0
        self.raw_temps: list[tuple[int, str]] = []
        self.publishes: list[tuple[int, str]] = []

    def visit_If(self, node: ast.If) -> None:
        guard = _posix_guard_kind(node.test)
        if guard == "posix-if":
            self.posix_depth += 1
            for stmt in node.body:
                self.visit(stmt)
            self.posix_depth -= 1
            for stmt in node.orelse:
                self.visit(stmt)
        elif guard == "win-if":
            for stmt in node.body:
                self.visit(stmt)
            self.posix_depth += 1
            for stmt in node.orelse:
                self.visit(stmt)
            self.posix_depth -= 1
        else:
            self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self.posix_depth == 0:
            raw = _is_raw_temp_dir_call(node)
            if raw is not None:
                self.raw_temps.append((node.lineno, raw))
            pub = _is_staged_publish_call(node)
            if pub is not None:
                self.publishes.append((node.lineno, pub))
        self.generic_visit(node)


class _WindowsS4UStaticGuard(ast.NodeVisitor):
    def __init__(self, rel: str) -> None:
        self.rel = rel
        self.posix_depth = 0
        self.violations: list[str] = []

    def visit_If(self, node: ast.If) -> None:
        guard = _posix_guard_kind(node.test)
        if guard == "posix-if":
            self.posix_depth += 1
            for stmt in node.body:
                self.visit(stmt)
            self.posix_depth -= 1
            for stmt in node.orelse:
                self.visit(stmt)
        elif guard == "win-if":
            for stmt in node.body:
                self.visit(stmt)
            self.posix_depth += 1
            for stmt in node.orelse:
                self.visit(stmt)
            self.posix_depth -= 1
        else:
            self.generic_visit(node)

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        saved = self.posix_depth
        for stmt in node.body[:3]:
            if isinstance(stmt, ast.If):
                src = ast.unparse(stmt.test)
                if any(tok in src for tok in (
                    'sys.platform != "linux"', "sys.platform != 'linux'",
                    'os.name == "nt"', "os.name == 'nt'",
                    'sys.platform == "win32"', "sys.platform == 'win32'",
                )) and all(isinstance(b, (ast.Return, ast.Raise)) for b in stmt.body):
                    self.posix_depth += 1
                    break
        if self.posix_depth == 0:
            fn_visitor = _FunctionStagingVisitor()
            for stmt in node.body:
                fn_visitor.visit(stmt)
            if fn_visitor.raw_temps and fn_visitor.publishes:
                self.violations.append(
                    f"{self.rel}:{node.lineno} ({node.name}): raw temp dir "
                    f"{fn_visitor.raw_temps} combined with staged publish {fn_visitor.publishes}"
                )
        self.generic_visit(node)
        self.posix_depth = saved

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_Call(self, node: ast.Call) -> None:
        if self.posix_depth == 0 and _is_unguarded_mkdir_700(node):
            self.violations.append(f"{self.rel}:{node.lineno}: unguarded {ast.unparse(node)}")
        self.generic_visit(node)


def test_no_unguarded_windows_s4u_private_dir_regressions() -> None:
    """Catch unguarded mkdir(mode=0o700) and raw temp-dir staged renames in Windows code."""
    violations: list[str] = []
    for path in _windows_s4u_guard_targets():
        rel = path.relative_to(_REPO_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        visitor = _WindowsS4UStaticGuard(rel)
        visitor.visit(tree)
        violations.extend(visitor.violations)
    assert not violations, (
        "Windows S4U private-directory ACL regression(s) detected:\n  - "
        + "\n  - ".join(violations)
    )
