"""The runtime resolvers follow a completed footprint migration (follow-the-move).

Live sessions keep calling the resolver with the root they started on. While
the migration has published its follow record, both real shells resolve the
slot of whichever footprint the install-footprint selector names, honor the
copy-window fence and keep the installer's ``AGENT_RT_FOLLOW=0`` opt-out.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_HOSTS = ["bash", "pwsh"]


def _posix(path: Path) -> str:
    value = path.as_posix()
    return "/" + value[0].lower() + value[2:] if os.name == "nt" else value


def _executable(host: str) -> str:
    executable = shutil.which(host)
    if host == "bash" and os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        executable = str(candidate) if candidate and candidate.is_file() else None
    if not executable:
        pytest.skip(f"{host} unavailable")
    return executable


def _legacy(home: Path) -> Path:
    return home / ".agent-worktrees"


def _app(home: Path) -> Path:
    return home / ".copilot-extensions" / "apps" / "agent-worktrees"


def _slot(root: Path, version: str) -> Path:
    slot = root / "versions" / version
    (slot / "bin").mkdir(parents=True, exist_ok=True)
    (slot / ".install-complete.json").write_text(json.dumps({
        "version": version, "completed_at": "2026-12-01T00:00:00Z", "pid": 1,
    }), encoding="utf-8")
    python = slot / "bin" / "python"
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    return python


@pytest.fixture
def home(tmp_path: Path) -> Path:
    root = tmp_path / "home"
    _slot(_legacy(root), "1.0.0")
    _slot(_app(root), "2.0.0")
    (root / ".copilot-extensions" / "footprint-migration").mkdir(parents=True)
    return root


def _publish(home: Path, selector: str, *, record: str | None = None) -> None:
    """The record ``footprint_follow.write_selected`` publishes (indent=2)."""
    folder = home / ".copilot-extensions" / "footprint-migration"
    body = {
        "schema": "copilot-extensions.footprint-follow", "version": 1, "migrationId": "m-1",
        "direction": "forward" if selector == "new" else "backward",
        "selector": record or selector, "completedAt": "2026-12-01T00:00:00Z",
        "roots": [{"app": "agent-worktrees", "kind": "app", "legacy": str(_legacy(home)),
                   "new": str(_app(home))}],
    }
    (folder / "selected.json").write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    (home / ".copilot-extensions" / "install-footprint").write_text(
        selector + "\n", encoding="ascii")


def _fence(home: Path, pid: int, *, expires: float | None = None) -> Path:
    path = home / ".copilot-extensions" / "footprint-migration" / "fence"
    path.write_text(f"{pid} {int(expires or time.time() + 600)} m-1\n", encoding="ascii")
    return path


def _launch(host: str, home: Path, *, root: Path | None = None,
            env: dict[str, str] | None = None) -> subprocess.Popen[str]:
    executable = _executable(host)
    environ = {key: value for key, value in os.environ.items() if key.upper() not in {
        "AGENT_RT_ROOT", "AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER",
        "COPILOT_EXTENSIONS_BOOT_TRACE",
    }}
    environ.update(env or {})
    if host == "bash":
        environ["HOME"] = _posix(home)
        script = "set -eu; "
        if root is not None:
            script += f"AGENT_RT_ROOT='{_posix(root)}'; "
        script += f". '{_posix(_SCRIPTS / 'resolve-runtime.sh')}'; printf '%s' \"$AW_PY\""
        argv = [executable, "-c", script]
    else:
        environ["USERPROFILE"] = str(home)
        script = ""
        if root is not None:
            script += "$env:AGENT_RT_ROOT='" + str(root).replace("'", "''") + "'; "
        resolver = str(_SCRIPTS / "resolve-runtime.ps1").replace("'", "''")
        script += f". '{resolver}'; [Console]::Out.Write($AwPy)"
        argv = [executable, "-NoProfile", "-NonInteractive", "-Command", script]
    return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                            env=environ, creationflags=_NO_WINDOW)


def _resolve(host: str, home: Path, **kwargs: object) -> tuple[Path | None, str]:
    process = _launch(host, home, **kwargs)  # type: ignore[arg-type]
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err
    return _path(host, out), err


def _path(host: str, text: str) -> Path | None:
    text = text.strip()
    if not text:
        return None
    if host == "bash" and os.name == "nt" and text.startswith("/"):
        text = f"{text[1].upper()}:{text[2:]}"
    return Path(text)


def _started(pid: int) -> str:
    """``pid``'s start time in the migration census's units (as resolvers record it)."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.OpenProcess(0x1000, False, pid)
        assert handle, ctypes.get_last_error()
        try:
            times = [wintypes.FILETIME() for _ in range(4)]
            assert kernel.GetProcessTimes(handle, *(ctypes.byref(t) for t in times))
        finally:
            kernel.CloseHandle(handle)
        return str((times[0].dwHighDateTime << 32) | times[0].dwLowDateTime)
    if not sys.platform.startswith("linux"):
        # No process start time without /proc (macOS): resolvers register ``-``.
        return "-"
    text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    return str(int(text[text.rindex(")") + 2:].split()[19]))


def _python(root: Path, version: str) -> Path:
    return root / "versions" / version / "bin" / "python"


def _needs_native_pid_probe(host: str) -> None:
    if host == "bash" and os.name == "nt":
        pytest.skip("git-bash cannot probe a native Windows pid; Windows hooks use PowerShell")


def test_both_resolvers_carry_the_follow_contract_marker() -> None:
    for name in ("resolve-runtime.sh", "resolve-runtime.ps1"):
        text = (_SCRIPTS / name).read_text(encoding="utf-8")
        assert "# footprint-follow: 1" in text, name
        assert "COPILOT_FOOTPRINT_FENCE_OWNER" in text and "AGENT_RT_FOLLOW" in text, name


@pytest.mark.parametrize("installer", ["install.sh", "install.ps1"])
def test_the_installer_slot_probe_opts_out_of_following(installer: str) -> None:
    text = (_SCRIPTS / installer).read_text(encoding="utf-8")
    assert "AGENT_RT_FOLLOW" in text, installer


@pytest.mark.parametrize("host", _HOSTS)
def test_legacy_root_follows_a_completed_forward_migration(host: str, home: Path) -> None:
    assert _resolve(host, home)[0] == _python(_legacy(home), "1.0.0")
    _publish(home, "new")
    assert _resolve(host, home)[0] == _python(_app(home), "2.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_the_selector_alone_picks_the_followed_side(host: str, home: Path) -> None:
    # Published before the selector commits: legacy stays selected, and a root
    # pinned to the new side already follows back to it.
    _publish(home, "legacy", record="new")
    assert _resolve(host, home)[0] == _python(_legacy(home), "1.0.0")
    assert _resolve(host, home, root=_app(home))[0] == _python(_legacy(home), "1.0.0")
    # The record's own selector field is informational once the selector commits.
    _publish(home, "new", record="legacy")
    assert _resolve(host, home)[0] == _python(_app(home), "2.0.0")
    # An unreadable selector follows nothing.
    (home / ".copilot-extensions" / "install-footprint").write_text("newer\n", encoding="ascii")
    assert _resolve(host, home)[0] == _python(_legacy(home), "1.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_a_pinned_new_root_follows_a_rollback(host: str, home: Path) -> None:
    _publish(home, "new")
    assert _resolve(host, home, root=_app(home))[0] == _python(_app(home), "2.0.0")
    _publish(home, "legacy")
    assert _resolve(host, home, root=_app(home))[0] == _python(_legacy(home), "1.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_follow_opt_out_resolves_the_named_root(host: str, home: Path) -> None:
    _publish(home, "new")
    found, _ = _resolve(host, home, env={"AGENT_RT_FOLLOW": "0"})
    assert found == _python(_legacy(home), "1.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_an_unrelated_root_never_follows(host: str, home: Path, tmp_path: Path) -> None:
    other = tmp_path / "other-runtime"
    _slot(other, "3.0.0")
    _publish(home, "new")
    assert _resolve(host, home, root=other)[0] == _python(other, "3.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_a_stale_fence_is_ignored(host: str, home: Path) -> None:
    _publish(home, "new")
    _fence(home, os.getpid(), expires=time.time() - 5)
    assert _resolve(host, home)[0] == _python(_app(home), "2.0.0")
    exited = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                            capture_output=True, text=True, check=True, creationflags=_NO_WINDOW)
    _fence(home, int(exited.stdout))
    assert _resolve(host, home)[0] == _python(_app(home), "2.0.0")


@pytest.mark.parametrize("host", _HOSTS)
def test_the_fence_owner_is_never_held(host: str, home: Path) -> None:
    _needs_native_pid_probe(host)
    _fence(home, os.getpid())
    started = time.monotonic()
    found, _ = _resolve(host, home, env={"COPILOT_FOOTPRINT_FENCE_OWNER": "m-1"})
    assert found == _python(_legacy(home), "1.0.0")
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("host", _HOSTS)
def test_a_live_fence_holds_callers_until_lowered_then_follows(host: str, home: Path) -> None:
    _needs_native_pid_probe(host)
    fence = _fence(home, os.getpid())
    waiters = fence.parent / "fence-waiters"
    process = _launch(host, home)
    try:
        deadline = time.monotonic() + 60
        while not (waiters.is_dir() and any(waiters.iterdir())):
            assert process.poll() is None, process.communicate()
            assert time.monotonic() < deadline, "the caller never registered as a fence waiter"
            time.sleep(0.1)
        # Bound to the fence's migration and to the waiting shell's own incarnation.
        marker = waiters / str(process.pid)
        assert marker.read_text(encoding="ascii").split() == ["m-1", _started(process.pid)]
        # The copy finishes: the record is published, then the fence lowered.
        _publish(home, "new")
        fence.unlink()
        out, err = process.communicate(timeout=60)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()
    assert process.returncode == 0, err
    assert _path(host, out) == _python(_app(home), "2.0.0")
    assert not any(waiters.iterdir())


# -- hooks --------------------------------------------------------------------------------
# hook_client (Python hooks) and hook-facts.ps1 (the native post-tool hook) find
# the resident and the nudge state through the same followed runtime root.

def _load(name: str):  # type: ignore[no-untyped-def]
    import importlib.util

    spec = importlib.util.spec_from_file_location(f"_follow_test_{name}", _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def hook_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_CONTEXT"):
        monkeypatch.delenv(name, raising=False)


def test_hook_scripts_carry_the_follow_contract_marker() -> None:
    for name in ("hook_runtime.py", "hook_client.py", "hook-facts.ps1"):
        assert "footprint-follow: 1" in (_SCRIPTS / name).read_text(encoding="utf-8"), name


@pytest.mark.usefixtures("hook_env")
def test_hook_client_selects_the_followed_runtime_root(home: Path) -> None:
    client = _load("hook_client")
    assert client._selected_runtime_root(home) == _legacy(home)
    _publish(home, "new")
    assert client._selected_runtime_root(home) == _app(home)
    assert client._runtime_python(home) == _python(_app(home), "2.0.0")
    _publish(home, "legacy", record="new")
    assert client._selected_runtime_root(home) == _legacy(home)


@pytest.mark.usefixtures("hook_env")
def test_hook_runtime_follows_a_rollback_and_honors_the_opt_out(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _load("hook_runtime")
    _publish(home, "legacy")
    assert runtime.follow_runtime_root(home, _app(home)) == _legacy(home)
    _publish(home, "new")
    assert runtime.follow_runtime_root(home, _app(home)) == _app(home)
    monkeypatch.setenv("AGENT_RT_FOLLOW", "0")
    assert runtime.follow_runtime_root(home, _legacy(home)) == _legacy(home)


@pytest.mark.usefixtures("hook_env")
def test_hook_runtime_holds_briefly_for_a_live_fence_then_writes_nothing(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _load("hook_runtime")
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_BUDGET_S", 0.5)
    _publish(home, "new")
    fence = _fence(home, os.getpid())
    markers: list[dict[str, str]] = []
    sleep = time.sleep

    def waiting(seconds: float) -> None:
        markers.append({path.name: path.read_text(encoding="ascii")
                        for path in (fence.parent / "fence-waiters").iterdir()})
        sleep(seconds)

    monkeypatch.setattr(runtime.time, "sleep", waiting)
    started = time.monotonic()
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    monkeypatch.setattr(runtime.time, "sleep", sleep)
    # Registered while it waited, bound to the migration and this process's start.
    assert markers and markers[0] == {str(os.getpid()): f"m-1 {_started(os.getpid())}\n"}
    assert time.monotonic() - started < 5
    # The budget is per hook process: a second lookup does not wait again.
    started = time.monotonic()
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert time.monotonic() - started < 0.4
    assert not any((fence.parent / "fence-waiters").iterdir())
    monkeypatch.setenv("COPILOT_FOOTPRINT_FENCE_OWNER", "m-1")
    assert runtime.follow_runtime_root(home, _legacy(home)) == _app(home)


@pytest.mark.usefixtures("hook_env")
def test_hook_runtime_ignores_an_expired_or_orphaned_fence(home: Path) -> None:
    runtime = _load("hook_runtime")
    _publish(home, "new")
    _fence(home, os.getpid(), expires=time.time() - 5)
    assert runtime.follow_runtime_root(home, _legacy(home)) == _app(home)
    exited = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                            capture_output=True, text=True, check=True, creationflags=_NO_WINDOW)
    _fence(home, int(exited.stdout))
    assert runtime.follow_runtime_root(home, _legacy(home)) == _app(home)


def _native_runtime(home: Path, *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    executable = _executable("pwsh")
    environ = {key: value for key, value in os.environ.items() if key.upper() not in {
        "AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_HOME",
    }}
    environ.update(env or {}, USERPROFILE=str(home))
    facts = str(_SCRIPTS / "hook-facts.ps1").replace("'", "''")
    legacy = str(_legacy(home)).replace("'", "''")
    script = (f". '{facts}'; try {{ [Console]::Out.Write((Get-FollowedWorktreesRuntime "
              f"$env:USERPROFILE '{legacy}')) }} catch {{ [Console]::Out.Write('fenced: ' + $_) }}")
    return subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, env=environ, timeout=120,
                          creationflags=_NO_WINDOW)


def test_native_post_tool_runtime_follows_and_is_fenced(home: Path) -> None:
    if os.name != "nt":
        pytest.skip("the native post-tool reader is Windows-only")
    assert _native_runtime(home).stdout == str(_legacy(home))
    _publish(home, "new")
    assert _native_runtime(home).stdout == str(_app(home))
    assert _native_runtime(home, env={"AGENT_RT_FOLLOW": "0"}).stdout == str(_legacy(home))
    _fence(home, os.getpid())
    assert _native_runtime(home).stdout.startswith("fenced: footprint migration m-1")
    owner = _native_runtime(home, env={"COPILOT_FOOTPRINT_FENCE_OWNER": "m-1"})
    assert owner.stdout == str(_app(home))


# -- the Python post-tool fallback ---------------------------------------------------------
# nudge_status (and bind_nudge through its tracking lookup) stamps counters and
# tracking records; after the switch they land on the selected footprint.

def _project(home: Path, root: Path, worktree: str) -> Path:
    tracking = root / "worktrees" / f"{worktree}.yaml"
    tracking.parent.mkdir(parents=True, exist_ok=True)
    tracking.write_text("status: active\nstatus_note_at: '2026-12-01T00:00:00Z'\n", encoding="utf-8")
    return tracking


def _with_project(home: Path, selector: str) -> None:
    _publish(home, selector)
    path = home / ".copilot-extensions" / "footprint-migration" / "selected.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["roots"].append({"app": "agent-worktrees", "kind": "project",
                            "legacy": str(home / ".demo"),
                            "new": str(home / ".copilot-extensions" / "repos" / "demo")})
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


@pytest.mark.usefixtures("hook_env")
def test_post_tool_fallback_counts_on_the_selected_footprint(
        home: Path, tmp_path: Path) -> None:
    nudge = _load("nudge_status")
    checkout = tmp_path / "src" / "wt-1"
    checkout.mkdir(parents=True)
    legacy = _project(home, home / ".demo", "wt-1")
    moved = _project(home, home / ".copilot-extensions" / "repos" / "demo", "wt-1")
    payload = {"cwd": str(checkout)}

    nudge.decide(payload, env={}, home=home)
    assert (_legacy(home) / "nudge-state").is_dir()
    assert not (_app(home) / "nudge-state").exists()
    assert nudge._find_tracking_yaml(str(checkout), home) == ("wt-1", legacy)

    _with_project(home, "new")
    assert nudge._find_tracking_yaml(str(checkout), home) == ("wt-1", moved)
    nudge.decide(payload, env={}, home=home)
    assert (_app(home) / "nudge-state").is_dir()

    # The selected side no longer has the record: nothing is stamped anywhere.
    moved.unlink()
    assert nudge._find_tracking_yaml(str(checkout), home) is None

    _with_project(home, "legacy")
    assert nudge._find_tracking_yaml(str(checkout), home) == ("wt-1", legacy)


@pytest.mark.usefixtures("hook_env")
def test_post_tool_fallback_writes_nothing_while_fenced(
        home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    nudge = _load("nudge_status")
    runtime = nudge._hook_runtime()
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_BUDGET_S", 0.3)
    checkout = tmp_path / "src" / "wt-1"
    checkout.mkdir(parents=True)
    _project(home, home / ".demo", "wt-1")
    _with_project(home, "new")
    _fence(home, os.getpid())
    assert nudge.decide({"cwd": str(checkout)}, env={}, home=home) is None
    assert nudge._find_tracking_yaml(str(checkout), home) is None
    assert not (_legacy(home) / "nudge-state").exists()
    assert not (_app(home) / "nudge-state").exists()