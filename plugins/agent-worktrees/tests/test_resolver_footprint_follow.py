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
import signal
import stat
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


_UNISOLATED = {
    "AGENT_RT_ROOT", "AGENT_RT_FOLLOW", "AGENT_RT_FENCE_WAIT", "COPILOT_FOOTPRINT_FENCE_OWNER",
    "COPILOT_EXTENSIONS_BOOT_TRACE", "COPILOT_EXTENSIONS_CONTEXT",
    "AGENT_WORKTREES_NO_SELFPROVISION", "AGENT_WORKTREES_INTERNAL_REQUIRE_RUNTIME",
}


def _launch(host: str, home: Path, *, root: Path | None = None,
            env: dict[str, str] | None = None, fenced: bool = False) -> subprocess.Popen[str]:
    """Source the resolver; ``fenced`` prints ``<python>|<fenced migration>`` after
    seeding a stale fenced value the resolver must clear."""
    executable = _executable(host)
    environ = {key: value for key, value in os.environ.items()
               if key.upper() not in _UNISOLATED}
    environ.update(env or {})
    if host == "bash":
        environ["HOME"] = _posix(home)
        script = "set -eu; "
        if root is not None:
            script += f"AGENT_RT_ROOT='{_posix(root)}'; "
        if fenced:
            script += "AW_FENCED=stale; "
        script += f". '{_posix(_SCRIPTS / 'resolve-runtime.sh')}'; printf '%s' \"$AW_PY\""
        if fenced:
            script += "; printf '|%s' \"$AW_FENCED\""
        argv = [executable, "-c", script]
    else:
        environ["USERPROFILE"] = str(home)
        script = ""
        if root is not None:
            script += "$env:AGENT_RT_ROOT='" + str(root).replace("'", "''") + "'; "
        if fenced:
            script += "$AwFenced = 'stale'; "
        resolver = str(_SCRIPTS / "resolve-runtime.ps1").replace("'", "''")
        script += f". '{resolver}'; [Console]::Out.Write($AwPy)"
        if fenced:
            script += "; [Console]::Out.Write('|' + $AwFenced)"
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
    """``pid``'s start time as recorded by the shell resolvers."""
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


def _python_started(pid: int) -> str:
    if sys.platform != "darwin":
        return _started(pid)
    from agent_worktrees.locks import process_start_time

    birth = process_start_time(pid)
    if birth is None:
        return "-"
    seconds, microseconds = map(int, birth.split(":"))
    return str(seconds * 1_000_000 + microseconds)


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


# -- a fence that outlasts the wait ---------------------------------------------------------
# The resolver then names the migration (AW_FENCED / $AwFenced) instead of only
# leaving the interpreter empty, so no caller mistakes the hold for a missing
# install: front doors and dispatchers exit 75 rather than self-provision or
# fall back to a PATH python that would write the legacy roots mid-copy.

def _fenced_resolve(host: str, home: Path, **env: str) -> tuple[str, str, str, float]:
    started = time.monotonic()
    process = _launch(host, home, env=env, fenced=True)
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err
    python, _, fenced = out.strip().rpartition("|")
    return python, fenced, err, time.monotonic() - started


@pytest.mark.parametrize("host", _HOSTS)
def test_a_fence_that_outlasts_the_wait_names_the_migration(host: str, home: Path) -> None:
    python, fenced, _, _ = _fenced_resolve(host, home)
    assert (_path(host, python), fenced) == (_python(_legacy(home), "1.0.0"), "")
    _needs_native_pid_probe(host)
    _publish(home, "new")
    _fence(home, os.getpid())
    python, fenced, err, elapsed = _fenced_resolve(host, home, AGENT_RT_FENCE_WAIT="1")
    assert (python, fenced) == ("", "m-1")
    assert "footprint migration m-1 is copying state; retry shortly" in err
    assert elapsed < 30
    # The override only shortens the hold; it is still a hold.
    python, fenced, _, _ = _fenced_resolve(host, home, AGENT_RT_FENCE_WAIT="0")
    assert (python, fenced) == ("", "m-1")


@pytest.mark.parametrize("host", _HOSTS)
def test_a_failed_recovery_holds_the_resolver_until_the_selector_is_repaired(
        host: str, home: Path) -> None:
    # The migration's fence ended with it; a compensating switch that left the
    # selector unreadable must not let callers pinned to either footprint diverge.
    _publish(home, "new")
    (home / ".copilot-extensions" / "footprint-migration" / "recovery").write_text(
        "m-1\n", encoding="ascii")
    python, fenced, _, _ = _fenced_resolve(host, home)
    assert (_path(host, python), fenced) == (_python(_app(home), "2.0.0"), "")
    selector = home / ".copilot-extensions" / "install-footprint"
    selector.write_text("garbage\n", encoding="ascii")
    python, fenced, err, _ = _fenced_resolve(host, home)
    assert (python, fenced) == ("", "m-1")
    assert "footprint migration m-1 left the install-footprint selector unreadable" in err
    selector.write_text("legacy\n", encoding="ascii")
    python, fenced, _, _ = _fenced_resolve(host, home)
    assert (_path(host, python), fenced) == (_python(_legacy(home), "1.0.0"), "")


@pytest.mark.usefixtures("hook_env")
def test_a_failed_recovery_holds_hook_writers_until_the_selector_is_repaired(home: Path) -> None:
    runtime = _load("hook_runtime")
    _publish(home, "new")
    (home / ".copilot-extensions" / "footprint-migration" / "recovery").write_text(
        "m-1\n", encoding="ascii")
    assert runtime.follow_runtime_root(home, _legacy(home)) == _app(home)
    selector = home / ".copilot-extensions" / "install-footprint"
    selector.write_text("garbage\n", encoding="ascii")
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert runtime.follow_runtime_root(home, _app(home)) is None
    if os.name == "nt":
        assert _native_runtime(home).stdout.startswith("fenced: footprint migration recovery holds")
    selector.write_text("legacy\n", encoding="ascii")
    assert runtime.follow_runtime_root(home, _app(home)) == _legacy(home)
    if os.name == "nt":
        assert _native_runtime(home).stdout == str(_legacy(home))


def _fenced_front_door(host: str, home: Path, tmp_path: Path, *,
                       provision: bool) -> tuple[subprocess.CompletedProcess[str], Path]:
    """Run a real CLI front door whose resolver is held past its wait."""
    plugin = _SCRIPTS.parent
    tools = tmp_path / "tools"
    tools.mkdir()
    payload = tmp_path / "selected-payload" / "scripts"
    payload.mkdir(parents=True)
    markers = tmp_path / "markers"
    markers.mkdir()
    bin_dir = _legacy(home) / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    (_legacy(home) / "payload-dir").write_text(str(payload.parent), encoding="utf-8")
    environ = {key: value for key, value in os.environ.items()
               if key.upper() not in _UNISOLATED}
    environ.update(AGENT_RT_FENCE_WAIT="1", FENCE_TEST_MARKERS=str(markers))
    if not provision:
        environ["AGENT_WORKTREES_NO_SELFPROVISION"] = "1"
    if host == "pwsh":
        shutil.copy2(_SCRIPTS / "resolve-runtime.ps1", bin_dir / "resolve-runtime.ps1")
        for name in ("python.cmd", "python3.cmd"):
            (tools / name).write_text(
                '@echo off\r\necho %*>"%FENCE_TEST_MARKERS%\\python"\r\nexit /b 0\r\n',
                encoding="ascii")
        (payload / "install.ps1").write_text(
            "# agent-worktrees:first-use-driver-nonblocking-v1\n"
            "[IO.File]::WriteAllText((Join-Path $env:FENCE_TEST_MARKERS 'installer'), 'ran')\n"
            "exit 0\n", encoding="utf-8")
        environ.update(USERPROFILE=str(home),
                       PATH=str(tools) + os.pathsep + environ.get("PATH", ""))
        argv = [_executable("pwsh"), "-NoProfile", "-NonInteractive", "-File",
                str(plugin / "bin" / "agent-worktrees.ps1"), "status"]
    else:
        shutil.copy2(_SCRIPTS / "resolve-runtime.sh", bin_dir / "resolve-runtime.sh")
        for name in ("python", "python3"):
            fake = tools / name
            fake.write_text('#!/bin/sh\nprintf "%s" "$*" > "$FENCE_TEST_MARKERS/python"\n',
                            encoding="utf-8")
            fake.chmod(0o755)
        (payload / "install.sh").write_text(
            '#!/bin/sh\nprintf ran > "$FENCE_TEST_MARKERS/installer"\n', encoding="utf-8")
        environ.update(HOME=str(home), PATH=str(tools) + os.pathsep + environ.get("PATH", ""))
        argv = [_executable("sh"), str(plugin / "bin" / "agent-worktrees"), "status"]
    result = subprocess.run(argv, capture_output=True, text=True, env=environ, timeout=120,
                            stdin=subprocess.DEVNULL, creationflags=_NO_WINDOW)
    return result, markers


@pytest.mark.parametrize("provision", [True, False], ids=["self-provision", "no-self-provision"])
@pytest.mark.parametrize("host", ["sh", "pwsh"])
def test_a_fenced_front_door_exits_75_without_provisioning_or_path_python(
        host: str, provision: bool, home: Path, tmp_path: Path) -> None:
    if (host == "pwsh") != (os.name == "nt"):
        pytest.skip("each front door is exercised on its native platform")
    _publish(home, "new")
    _fence(home, os.getpid())
    result, markers = _fenced_front_door(host, home, tmp_path, provision=provision)
    assert result.returncode == 75, result.stdout + result.stderr
    assert "footprint migration m-1 is copying state" in result.stderr
    assert sorted(path.name for path in markers.iterdir()) == []


def _function(source: str, opener: str) -> str:
    start = source.index(opener)
    return source[start:source.index("\n}\n", start) + 3]


def test_the_powershell_dispatcher_exits_75_while_fenced(home: Path) -> None:
    source = (_SCRIPTS / "invoke-payload-runtime.ps1").read_text(encoding="utf-8")
    function = _function(source.replace("\r\n", "\n"), "function Resolve-AgentWorktreesRuntime {")

    def quote(value: object) -> str:
        return "'" + str(value).replace("'", "''") + "'"

    script = (
        "$ErrorActionPreference = 'Stop'\n"
        "function Exit-WorktreesEntry([int]$Code, [string]$Cause) {\n"
        "    [Console]::Out.Write(\"exit $Code $Cause\"); exit $Code }\n"
        "function Get-AdmittedRuntimePython([string]$Interpreter) { return $Interpreter }\n"
        f"$runtimeRoot = {quote(_legacy(home))}\n"
        f"$runtimeResolver = {quote(_SCRIPTS / 'resolve-runtime.ps1')}\n"
        f"{function}"
        "[Console]::Out.Write('resolved ' + (Resolve-AgentWorktreesRuntime))\n"
    )
    environ = {key: value for key, value in os.environ.items() if key.upper() not in _UNISOLATED}
    environ.update(USERPROFILE=str(home), AGENT_RT_FENCE_WAIT="1")

    def dispatch() -> subprocess.CompletedProcess[str]:
        return subprocess.run([_executable("pwsh"), "-NoProfile", "-NonInteractive", "-Command",
                               script], capture_output=True, text=True, env=environ,
                              timeout=120, creationflags=_NO_WINDOW)

    _publish(home, "new")
    result = dispatch()
    assert (result.returncode, result.stdout) == (
        0, f"resolved {_python(_app(home), '2.0.0')}"), result.stderr
    _fence(home, os.getpid())
    result = dispatch()
    assert (result.returncode, result.stdout) == (75, "exit 75 runtime-selection-failed"), \
        result.stderr


def test_the_posix_dispatcher_exits_75_while_fenced(home: Path) -> None:
    _needs_native_pid_probe("bash")
    source = (_SCRIPTS / "invoke-payload-runtime.sh").read_text(encoding="utf-8")
    function = _function(source, "resolve_runtime() {")
    script = (
        "set -euo pipefail\n"
        "worktrees_entry_fail() { printf 'exit %s %s' \"$1\" \"${2:-}\"; exit \"$1\"; }\n"
        "admit_runtime_python() { printf '%s' \"$1\"; }\n"
        f"RUNTIME_ROOT='{_posix(_legacy(home))}'\n"
        f"RUNTIME_RESOLVER='{_posix(_SCRIPTS / 'resolve-runtime.sh')}'\n"
        f"{function}"
        "resolve_runtime\nprintf 'resolved %s' \"$AGENT_RT_PY\"\n"
    )
    environ = {key: value for key, value in os.environ.items() if key.upper() not in _UNISOLATED}
    environ.update(HOME=_posix(home), AGENT_RT_FENCE_WAIT="1")

    def dispatch() -> subprocess.CompletedProcess[str]:
        return subprocess.run([_executable("bash"), "-c", script], capture_output=True,
                              text=True, env=environ, timeout=120, creationflags=_NO_WINDOW)

    _publish(home, "new")
    result = dispatch()
    assert (result.returncode, result.stdout) == (
        0, f"resolved {_python(_app(home), '2.0.0')}"), result.stderr
    _fence(home, os.getpid())
    result = dispatch()
    assert (result.returncode, result.stdout) == (75, "exit 75 runtime-selection-failed"), \
        result.stderr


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
    assert markers and markers[0] == {str(os.getpid()): f"m-1 {_python_started(os.getpid())}\n"}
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


# -- a fence being replaced -----------------------------------------------------------------
# On Windows a reader can fail to open the fence while the migration replaces it
# (a sharing violation). Readers reread it; one that stays unreadable holds the
# caller rather than reading as no fence, which would let it write mid-copy.

@pytest.mark.usefixtures("hook_env")
def test_hook_runtime_rereads_a_fence_being_replaced_and_is_held_by_an_unreadable_one(
        home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    runtime = _load("hook_runtime")
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_READ_PAUSE_S", 0.0, raising=False)
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_BUDGET_S", 0.3)
    _publish(home, "new")
    fence = _fence(home, os.getpid())
    failing = [3]
    read_text = Path.read_text

    def replacing(self: Path, *args: object, **kwargs: object) -> str:
        if self == fence and failing[0]:
            if failing[0] > 0:
                failing[0] -= 1
            raise PermissionError(13, "Permission denied", str(self))
        return read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", replacing)
    assert runtime._follow_fence(fence.parent) == "m-1"
    failing[0] = -1
    assert runtime._follow_fence(fence.parent) == "?"
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert "worktree-manager footprint migrate --status" in capsys.readouterr().err
    failing[0] = 0
    fence.rename(fence.with_name("quarantined-fence"))
    assert runtime.follow_runtime_root(home, _legacy(home)) == _app(home)


@pytest.mark.parametrize("shell", ["bash", "pwsh"])
@pytest.mark.parametrize("record", [
    b"damaged fence\n", b"1 1 fixture-owner\ndamaged trailing fields\n",
    b"1 1\x00 fixture-owner\n", b"1 1 invalid-\xff\n",
])
def test_resolver_refuses_a_malformed_fence_with_status_guidance(
    home: Path, shell: str, record: bytes,
) -> None:
    _publish(home, "new")
    fence = _fence(home, os.getpid())
    fence.write_bytes(record)
    python, fenced, err, _ = _fenced_resolve(shell, home, AGENT_RT_FENCE_WAIT="0")
    assert (python, fenced) == ("", "?"), err
    assert "worktree-manager footprint migrate --status" in err


def test_powershell_readers_refuse_a_link_to_an_expired_fence(home: Path) -> None:
    _publish(home, "new")
    fence = _fence(home, os.getpid(), expires=1)
    target = fence.with_name("expired-fixture")
    fence.rename(target)
    try:
        fence.symlink_to(target)
    except OSError as error:
        if os.name == "nt" and getattr(error, "winerror", None) == 1314:
            pytest.skip("fixture cannot create a symlink without Developer Mode")
        raise
    python, fenced, err, _ = _fenced_resolve("pwsh", home, AGENT_RT_FENCE_WAIT="0")
    assert (python, fenced) == ("", "?"), err
    assert "worktree-manager footprint migrate --status" in err
    assert _native_runtime(home).stdout.startswith("fenced: footprint migration write fence is unreadable")


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell fixture")
def test_unchanged_posix_fence_samples_are_not_reparsed(tmp_path: Path) -> None:
    resolver = (_SCRIPTS / "resolve-runtime.sh").read_text("utf-8")
    function = resolver[resolver.index("_aw_fence_active() {"):resolver.index("_aw_follow_selector() {")]
    script = function + r"""
_aw_fdir=$1
_aw_fence_cached_bytes=
_aw_fence_record=
awk() {
    printf 'parse\n' >> "$_aw_fdir/parses"
    command awk "$@"
}
printf '1 1 fixture-owner\n' > "$_aw_fdir/fence"
for n in 1 2 3 4; do
    _aw_fence_active
    [ -z "$_aw_fence_id" ] || exit 1
done
printf '1 1 fixture\000owner\n' > "$_aw_fdir/fence"
for n in 1 2 3 4; do
    _aw_fence_active
    [ "$_aw_fence_id" = '?' ] || exit 1
done
"""
    result = subprocess.run(
        [_executable("bash"), "-e", "-c", script, "--", str(tmp_path)],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "parses").read_text("ascii").splitlines() == ["parse", "parse"]


def test_native_readers_are_held_by_a_fence_they_cannot_read(home: Path) -> None:
    if os.name != "nt":
        pytest.skip("a fence being replaced is unreadable only on Windows")
    _publish(home, "new")
    fence = _fence(home, os.getpid())
    # A writer's handle denies the native readers' FileShare.Read open, as a
    # replacement in progress does.
    with open(fence, "r+b"):
        python, fenced, err, _ = _fenced_resolve("pwsh", home, AGENT_RT_FENCE_WAIT="1")
        assert (python, fenced) == ("", "?"), err
        assert "worktree-manager footprint migrate --status" in err
        assert _native_runtime(home).stdout.startswith("fenced: footprint migration write fence is unreadable")
    assert _native_runtime(home).stdout.startswith("fenced: footprint migration m-1")


@pytest.mark.parametrize("host", _HOSTS)
def test_reconciliation_hold_blocks_shell_resolvers_without_an_active_fence(home: Path, host: str) -> None:
    _publish(home, "new")
    hold = home / ".copilot-extensions" / "footprint-migration" / "reconciliation-hold"
    hold.write_text("fixture\n", encoding="ascii")
    python, fenced, err, _ = _fenced_resolve(host, home, AGENT_RT_FENCE_WAIT="0")
    assert (python, fenced) == ("", "?"), err
    assert "reconciliation holds writers" in err
    hold.unlink()
    python, fenced, _, _ = _fenced_resolve(host, home, AGENT_RT_FENCE_WAIT="0")
    assert (_path(host, python), fenced) == (_python(_app(home), "2.0.0"), "")


@pytest.mark.usefixtures("hook_env")
def test_reconciliation_hold_blocks_python_and_powershell_hook_writers(home: Path) -> None:
    _publish(home, "new")
    hold = home / ".copilot-extensions" / "footprint-migration" / "reconciliation-hold"
    hold.write_text("fixture\n", encoding="ascii")
    runtime = _load("hook_runtime")
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert _native_runtime(home).stdout.startswith("fenced: footprint migration reconciliation holds writers")
    hold.unlink()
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


# -- writer leases -------------------------------------------------------------------------
# A hook runs a payload script under a shared interpreter, so the migration's
# census cannot tell from its image or command line that it writes a migrated
# root. It leases itself before it reads the fence; the drain waits for leased
# writers, including one that resolved the outgoing root just before the fence.

def _leases(home: Path) -> list[str]:
    folder = home / ".copilot-extensions" / "footprint-writers"
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


@pytest.mark.usefixtures("hook_env")
@pytest.mark.parametrize("include_cwd", [False, True])
def test_resident_nudge_holds_lease_only_while_writing_and_follows_switch(
    home: Path, monkeypatch: pytest.MonkeyPatch, include_cwd: bool,
) -> None:
    from agent_worktrees import __main__ as core
    from agent_worktrees import config, git_ops
    from agent_worktrees import session_binding_cli as bindings
    from agent_worktrees.status_segment_cache import _StatusSegmentCache

    nudge = _load("nudge_status")
    checkout = home / "checkout"
    checkout.mkdir()
    legacy_tracking = _project(home, home / ".demo", "fixture")
    selected_tracking = home / ".copilot-extensions/repos/demo/worktrees/fixture.yaml"
    record = (
        f"worktree_id: fixture\nbranch: worktree/fixture\nworktree_path: {json.dumps(str(checkout))}\n"
        "repo: demo\nstatus: active\n"
    )
    legacy_tracking.write_text(record, encoding="utf-8")
    _with_project(home, "legacy")
    lease = f"{os.getpid()}.{_python_started(os.getpid())}"
    fence = home / ".copilot-extensions" / "footprint-migration" / "fence"
    original = nudge._update_counter
    expected_root = _legacy(home)

    def update(root: Path, *args: object) -> object:
        assert root == expected_root
        assert _leases(home) == [lease]
        _fence(home, os.getpid())
        assert _leases(home) == [lease]
        return original(root, *args)

    monkeypatch.setattr(nudge, "_update_counter", update)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_AGENDA_NUDGE", "0")
    monkeypatch.setattr(config, "tracking_dir", lambda: legacy_tracking.parent)
    monkeypatch.setattr(bindings, "_activate_project_for_path", lambda _cwd: None)
    monkeypatch.setattr(bindings, "_bind_nudge_should_fire", lambda _record: True)
    monkeypatch.setattr(git_ops, "_windows_observation", lambda: False)
    policy = core._ResidentHookPolicy(None)
    monkeypatch.setattr(policy, "_module", lambda name: nudge._hook_runtime() if name == "hook_runtime.py" else nudge)
    monkeypatch.setattr(policy, "mutation_targets", lambda _payload: [])
    cache = _StatusSegmentCache()
    monkeypatch.setattr(cache, "activate_hook_project", lambda *_args: None)

    def post() -> None:
        payload = {"workingDirectory": str(checkout)}
        if include_cwd:
            payload["cwd"] = str(home / "other-checkout")
        core._resident_hook_decision("postToolUse", payload, segment_cache=cache, policy=policy)

    post()
    assert _leases(home) == []
    assert (_legacy(home) / "nudge-state/fixture.json").is_file()
    post()
    assert _leases(home) == []
    assert not (fence.parent / "fence-waiters" / str(os.getpid())).exists()
    assert not legacy_tracking.with_suffix(".bind-nudge-at").exists()

    _with_project(home, "new")
    fence.unlink()
    legacy_tracking.unlink()
    legacy_tracking.parent.rmdir()
    selected_tracking.parent.mkdir(parents=True)
    selected_tracking.write_text(record + "status_note_at: '2026-12-27T00:00:00+00:00'\n", encoding="utf-8")
    expected_root = _app(home)
    monkeypatch.setattr(nudge, "_update_counter", original)
    post()
    sidecar = _app(home) / "nudge-state/fixture.json"
    assert json.loads(sidecar.read_text(encoding="utf-8"))["seen_note_at"] is not None
    assert selected_tracking.with_suffix(".bind-nudge-at").is_file()
    assert not legacy_tracking.parent.exists()
    assert _leases(home) == []


@pytest.mark.usefixtures("hook_env")
@pytest.mark.parametrize(("linked", "preexisting"), [(False, False), (True, False), (False, True)])
def test_lifetime_lease_from_another_runtime_alias_is_not_released_by_resident(
    home: Path, linked: bool, preexisting: bool,
) -> None:
    alias = home
    if linked:
        alias = home.parent / "alias"
        try:
            alias.symlink_to(home, target_is_directory=True)
        except OSError as error:
            pytest.skip(f"symlink unavailable: {error}")
    resident = _load("nudge_status")._hook_runtime()
    standalone = _load("hook_runtime")
    if preexisting:
        assert standalone.follow_runtime_root(alias, _legacy(alias)) == _legacy(alias)
    with resident.resident_writer_scope(home) as admitted:
        assert admitted and _leases(home) == [f"{os.getpid()}.{_python_started(os.getpid())}"]
        assert standalone.follow_runtime_root(alias, _legacy(alias)) == _legacy(alias)
    held = _leases(home)
    assert len(held) == 1
    with resident.resident_writer_scope(home) as admitted:
        assert admitted
        assert resident.follow_runtime_root(home, _legacy(home)) == _legacy(home)
    assert _leases(home) == held


@pytest.mark.skipif(os.name != "posix", reason="POSIX first-creation mode")
@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.usefixtures("hook_env")
def test_python_hook_creates_private_lease_directories_without_rechmod(
    tmp_path: Path, existing: bool,
) -> None:
    runtime = _load("hook_runtime")
    home = tmp_path / "home"
    home.mkdir()
    suite = home / ".copilot-extensions"
    writers = suite / "footprint-writers"
    previous_umask = os.umask(0o002)
    try:
        if existing:
            suite.mkdir(mode=0o750)
            writers.mkdir(mode=0o750)
        assert runtime.follow_runtime_root(home, _legacy(home)) == _legacy(home)
    finally:
        os.umask(previous_umask)

    mode = 0o750 if existing else 0o700
    assert stat.S_IMODE(suite.stat().st_mode) == stat.S_IMODE(writers.stat().st_mode) == mode
    (lease,) = writers.iterdir()
    assert stat.S_IMODE(lease.stat().st_mode) == 0o600


@pytest.mark.usefixtures("hook_env")
def test_a_hook_that_resolved_before_the_fence_stays_a_leased_writer(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = _load("hook_runtime")
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_BUDGET_S", 5.0)
    # Resolved the outgoing root before the migration fenced: the lease names this
    # process incarnation in the census's units, so the drain counts it as a writer.
    assert runtime.follow_runtime_root(home, _legacy(home)) == _legacy(home)
    lease = f"{os.getpid()}.{_python_started(os.getpid())}"
    assert _leases(home) == [lease]
    _publish(home, "new")
    fence = _fence(home, os.getpid())
    waiters = fence.parent / "fence-waiters"
    # It may already be writing the outgoing root: it never parks at the fence
    # (a parked waiter is excused from the drain) and writes nothing, whichever
    # module instance resolves next in this process.
    started = time.monotonic()
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert _load("nudge_status")._hook_runtime().follow_runtime_root(home, _legacy(home)) is None
    assert time.monotonic() - started < 1
    assert not waiters.exists() or not any(waiters.iterdir())
    assert _leases(home) == [lease]


@pytest.mark.usefixtures("hook_env")
def test_a_hook_that_cannot_lease_writes_nothing(
        home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Without its lease the drain cannot see this writer, fenced or not: a
    # migration fencing after this resolution would copy past its writes.
    runtime = _load("hook_runtime")
    monkeypatch.setattr(runtime, "_FOLLOW_FENCE_BUDGET_S", 5.0)
    (home / ".copilot-extensions" / "footprint-writers").write_text("", encoding="ascii")
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    _publish(home, "new")
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    _fence(home, os.getpid())
    started = time.monotonic()
    assert runtime.follow_runtime_root(home, _legacy(home)) is None
    assert time.monotonic() - started < 1


@pytest.mark.usefixtures("hook_env")
def test_a_hook_leases_a_suite_that_does_not_exist_yet(home: Path) -> None:
    runtime = _load("hook_runtime")
    shutil.rmtree(home / ".copilot-extensions", ignore_errors=True)
    assert runtime.follow_runtime_root(home, _legacy(home)) == _legacy(home)
    assert _leases(home) == [f"{os.getpid()}.{_python_started(os.getpid())}"]


@pytest.mark.usefixtures("hook_env")
def test_a_hook_leases_each_profile_it_writes(home: Path, tmp_path: Path) -> None:
    runtime = _load("hook_runtime")
    other = tmp_path / "other-home"
    (other / ".agent-worktrees").mkdir(parents=True)
    lease = f"{os.getpid()}.{_python_started(os.getpid())}"
    assert runtime.follow_runtime_root(home, _legacy(home)) == _legacy(home)
    assert runtime.follow_runtime_root(other, _legacy(other)) == _legacy(other)
    assert _leases(home) == [lease] and _leases(other) == [lease]


def test_a_python_hook_lease_ends_with_its_process(home: Path) -> None:
    code = (
        "import importlib.util, os, sys, time\nfrom pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('hook_runtime', {str(_SCRIPTS / 'hook_runtime.py')!r})\n"
        "module = importlib.util.module_from_spec(spec)\nspec.loader.exec_module(module)\n"
        "home = Path(sys.argv[1])\n"
        "print(module.follow_runtime_root(home, home / '.agent-worktrees'))\n"
        "print(f'{os.getpid()}.{module._follow_started()}', flush=True)\n"
        "if sys.argv[2] == 'wait':\n    time.sleep(120)\n"
    )
    environ = {key: value for key, value in os.environ.items()
               if key.upper() not in {"AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER"}}
    exited = subprocess.run([sys.executable, "-c", code, str(home), "exit"], capture_output=True,
                            text=True, env=environ, timeout=60, creationflags=_NO_WINDOW, check=True)
    resolved, lease = exited.stdout.splitlines()
    assert resolved == str(_legacy(home))
    assert lease.split(".")[1] != "-" or sys.platform == "darwin"
    assert _leases(home) == []
    if sys.platform != "win32":
        return
    # On Windows the lease goes with the process however it ends.
    process = subprocess.Popen([sys.executable, "-c", code, str(home), "wait"], stdout=subprocess.PIPE,
                               text=True, env=environ, creationflags=_NO_WINDOW)
    try:
        assert process.stdout is not None
        process.stdout.readline()
        lease = process.stdout.readline().strip()
        # A venv interpreter may run behind a redirector: the lease names the real one.
        pid = int(lease.split(".")[0])
        assert lease == f"{pid}.{_python_started(pid)}"
        assert _leases(home) == [lease]
        os.kill(pid, signal.SIGTERM)
    finally:
        process.kill()
        process.communicate(timeout=60)
    assert _leases(home) == []


def test_a_native_hook_leases_itself_until_it_exits(home: Path) -> None:
    if os.name != "nt":
        pytest.skip("the native post-tool reader is Windows-only")
    executable = _executable("pwsh")
    environ = {key: value for key, value in os.environ.items() if key.upper() not in {
        "AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_HOME",
    }}
    environ["USERPROFILE"] = str(home)
    facts = str(_SCRIPTS / "hook-facts.ps1").replace("'", "''")
    legacy = str(_legacy(home)).replace("'", "''")
    writers = str(home / ".copilot-extensions" / "footprint-writers").replace("'", "''")
    script = (
        f". '{facts}'; $first = Get-FollowedWorktreesRuntime $env:USERPROFILE '{legacy}'; "
        f"$null = Get-FollowedWorktreesRuntime $env:USERPROFILE '{legacy}'; "
        f"$names = @([IO.Directory]::GetFiles('{writers}') | ForEach-Object {{ [IO.Path]::GetFileName($_) }}); "
        "[Console]::Out.Write(\"$first|$PID|$($names -join ',')\")"
    )
    result = subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                            capture_output=True, text=True, env=environ, timeout=120,
                            creationflags=_NO_WINDOW)
    resolved, pid, names = result.stdout.split("|")
    assert resolved == str(_legacy(home)), result.stderr
    # One lease per process, named as the census names the pwsh incarnation.
    assert len(names.split(",")) == 1 and names.startswith(f"{pid}."), names
    assert names.split(".")[1].isdigit()
    assert _leases(home) == []


def _native_leases(*homes: Path) -> subprocess.CompletedProcess[str]:
    """Resolve each home's root in one pwsh process; print the roots and its leases."""
    executable = _executable("pwsh")
    environ = {key: value for key, value in os.environ.items() if key.upper() not in {
        "AGENT_RT_FOLLOW", "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_CONTEXT", "AGENT_HOME",
    }}
    environ["USERPROFILE"] = str(homes[0])
    facts = str(_SCRIPTS / "hook-facts.ps1").replace("'", "''")
    calls = []
    for home in homes:
        quoted = str(home).replace("'", "''")
        legacy = str(_legacy(home)).replace("'", "''")
        writers = str(home / ".copilot-extensions" / "footprint-writers").replace("'", "''")
        calls.append(
            f"try {{ $root = Get-FollowedWorktreesRuntime '{quoted}' '{legacy}' }} "
            f"catch {{ $root = 'fenced: ' + $_ }}; "
            f"$names = if ([IO.Directory]::Exists('{writers}')) {{ @([IO.Directory]::GetFiles('{writers}') | "
            f"ForEach-Object {{ [IO.Path]::GetFileName($_) }}) -join ',' }} else {{ '' }}; "
            f"[Console]::Out.WriteLine(\"$root|$PID|$names\")"
        )
    script = f". '{facts}'; " + "; ".join(calls)
    return subprocess.run([executable, "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, text=True, env=environ, timeout=120,
                          creationflags=_NO_WINDOW)


def test_a_native_hook_leases_a_suite_that_does_not_exist_yet(home: Path) -> None:
    if os.name != "nt":
        pytest.skip("the native post-tool reader is Windows-only")
    shutil.rmtree(home / ".copilot-extensions", ignore_errors=True)
    result = _native_leases(home)
    root, pid, names = result.stdout.strip().split("|")
    assert root == str(_legacy(home)), result.stderr
    assert names.startswith(f"{pid}.") and "," not in names
    assert _leases(home) == []


def test_a_native_hook_that_cannot_lease_writes_nothing(home: Path) -> None:
    if os.name != "nt":
        pytest.skip("the native post-tool reader is Windows-only")
    (home / ".copilot-extensions" / "footprint-writers").write_text("", encoding="ascii")
    assert _native_runtime(home).stdout.startswith("fenced: footprint migration writer lease unavailable")


def test_a_native_hook_leases_each_profile_it_writes(home: Path, tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("the native post-tool reader is Windows-only")
    # The post-tool root follows AGENT_HOME while nudge state follows USERPROFILE.
    other = tmp_path / "agent-home"
    (other / ".agent-worktrees").mkdir(parents=True)
    result = _native_leases(other, home, other)
    lines = [line.split("|") for line in result.stdout.strip().splitlines()]
    assert [line[0] for line in lines] == [str(_legacy(other)), str(_legacy(home)), str(_legacy(other))], (
        result.stderr)
    pid = lines[0][1]
    assert lines[0][2].startswith(f"{pid}.") and lines[1][2] == lines[0][2] == lines[2][2]
    assert _leases(home) == [] and _leases(other) == []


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


@pytest.mark.usefixtures("hook_env")
def test_a_first_migration_bind_lookup_leases_before_it_stamps(
        home: Path, tmp_path: Path) -> None:
    # No migration has run yet, so there is no migration folder. bind_nudge still
    # stamps beside the record its lookup found: the lookup leases first, so a
    # migration fencing next drains that stamp instead of copying past it.
    shutil.rmtree(home / ".copilot-extensions" / "footprint-migration")
    checkout = tmp_path / "src" / "wt-1"
    checkout.mkdir(parents=True)
    tracking = _project(home, home / ".demo", "wt-1")
    bind = _load("bind_nudge")
    assert bind.decide({"cwd": str(checkout)}, home=home) is not None
    assert (tracking.parent / "wt-1.bind-nudge-at").is_file()
    assert _leases(home) == [f"{os.getpid()}.{_python_started(os.getpid())}"]


@pytest.mark.usefixtures("hook_env")
def test_a_first_migration_bind_lookup_that_cannot_lease_stamps_nothing(
        home: Path, tmp_path: Path) -> None:
    shutil.rmtree(home / ".copilot-extensions" / "footprint-migration")
    (home / ".copilot-extensions" / "footprint-writers").write_text("", encoding="ascii")
    checkout = tmp_path / "src" / "wt-1"
    checkout.mkdir(parents=True)
    tracking = _project(home, home / ".demo", "wt-1")
    assert _load("bind_nudge").decide({"cwd": str(checkout)}, home=home) is None
    assert _load("nudge_status")._find_tracking_yaml(str(checkout), home) is None
    assert not (tracking.parent / "wt-1.bind-nudge-at").exists()
