"""Tests for native loopback TCP sessionEnd fast-path in deregister-session.ps1."""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = PLUGIN_ROOT / "scripts"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _powershell_executables() -> list[str]:
    found: list[str] = []
    for name in ("pwsh", "powershell.exe"):
        exe = shutil.which(name)
        if exe and exe not in found:
            found.append(exe)
    return found


def _prepare_managed_fixture(tmp_path: Path) -> tuple[Path, Path, dict[str, Any]]:
    """Create a minimal managed repo + prepared managed-session.json cache."""
    import importlib.util

    home = tmp_path / "home"
    registry = home / ".agent-worktrees"
    registry.mkdir(parents=True)
    repo = tmp_path / "repo"
    git_dir = repo / ".git"
    for folder in ("objects", "refs"):
        (git_dir / folder).mkdir(parents=True)
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (registry / "projects.yaml").write_text(
        'projects:\n  demo:\n    config_dir: "~/.demo"\n',
        encoding="utf-8",
    )
    platform_key = "windows" if os.name == "nt" else "linux"
    (registry / "repos.yaml").write_text(
        f"repos:\n  demo:\n    class: worktree\n    {platform_key}: {json.dumps(str(repo))}\n",
        encoding="utf-8",
    )
    session_id = "11111111-2222-3333-4444-555555555555"
    (home / ".copilot" / "session-state" / session_id).mkdir(parents=True)
    event: dict[str, Any] = {
        "sessionId": session_id,
        "cwd": str(repo),
        "reason": "user_exit",
    }
    spec = importlib.util.spec_from_file_location(
        "_test_managed_session_helper", SCRIPTS / "managed_session.py",
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    prev_ctx = os.environ.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    prev_copilot = os.environ.pop("COPILOT_HOME", None)
    prev_agent_home = os.environ.pop("AGENT_HOME", None)
    try:
        assert mod.admitted(event, home=home) is True
    finally:
        if prev_ctx is not None:
            os.environ["COPILOT_EXTENSIONS_CONTEXT"] = prev_ctx
        if prev_copilot is not None:
            os.environ["COPILOT_HOME"] = prev_copilot
        if prev_agent_home is not None:
            os.environ["AGENT_HOME"] = prev_agent_home
    marker = (
        home
        / ".copilot"
        / "session-state"
        / session_id
        / "agent-worktrees"
        / "managed-session.json"
    )
    assert marker.is_file()
    return home, repo, event


def _start_stub_server(
    handler: Callable[[dict[str, Any]], dict[str, Any]],
) -> tuple[int, list[dict[str, Any]], threading.Thread, socket.socket]:
    seen: list[dict[str, Any]] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(10.0)
    port = int(srv.getsockname()[1])

    def _serve() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                conn.settimeout(5.0)
                buf = b""
                while b"\n" not in buf and len(buf) < 1048576:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
                line = buf.split(b"\n", 1)[0]
                req = json.loads(line.decode("utf-8"))
                seen.append(req)
                reply = handler(req)
                conn.sendall((json.dumps(reply, separators=(",", ":")) + "\n").encode("utf-8"))
        except OSError:
            pass

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    return port, seen, thread, srv


def _base_env(home: Path, repo: Path, *, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
        "COMSPEC": os.environ.get("COMSPEC", r"C:\Windows\System32\cmd.exe"),
        "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
        "TEMP": os.environ.get("TEMP", str(home)),
        "TMP": os.environ.get("TMP", str(home)),
        "USERPROFILE": str(home),
        "HOME": str(home),
        "COPILOT_PROJECT_DIR": str(repo),
        "PATH": os.environ.get("PATH", ""),
    }
    if extra:
        env.update(extra)
    return env


def _copy_payload_with_canary_resolver(tmp_path: Path) -> tuple[Path, Path]:
    """Copy deregister-session scripts with an instrumented resolve-runtime.ps1 canary."""
    scripts_copy = tmp_path / "payload-canary" / "scripts"
    scripts_copy.mkdir(parents=True)
    for name in ("deregister-session.ps1", "managed-session.ps1"):
        shutil.copy2(SCRIPTS / name, scripts_copy / name)
    resolver_marker = tmp_path / "resolver-invoked"
    escaped = str(resolver_marker).replace("'", "''")
    (scripts_copy / "resolve-runtime.ps1").write_text(
        f"[IO.File]::WriteAllText('{escaped}', 'invoked')\n"
        "throw 'legacy fallback resolver must not run'\n",
        encoding="utf-8",
    )
    return scripts_copy / "deregister-session.ps1", resolver_marker


def test_managed_session_runtime_root_avoids_powershell_management_cmdlets() -> None:
    text = (SCRIPTS / "managed-session.ps1").read_text(encoding="utf-8")
    start = text.index("function Get-ManagedWorktreesRuntimeRoot")
    end = text.index("function Get-ManagedWorktreesPython")
    body = text[start:end]
    for slow_cmdlet in ("Join-Path", "Split-Path", "Get-Item"):
        assert slow_cmdlet not in body
    assert "[IO.Path]::Combine" in body


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
@pytest.mark.parametrize("shell_name", ["pwsh", "powershell.exe"])
def test_deregister_session_sends_direct_tcp_without_spawning_python(
    tmp_path: Path, shell_name: str,
) -> None:
    shell = shutil.which(shell_name)
    if not shell:
        pytest.skip(f"{shell_name} unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    script_path, resolver_marker = _copy_payload_with_canary_resolver(tmp_path)
    # Also place a canary python.cmd ahead on PATH; neither resolver nor Python may run.
    shims = tmp_path / "shims"
    shims.mkdir()
    marker = shims / "python-invoked"
    (shims / "python.cmd").write_text(
        f'@echo invoked>>"{marker}"\r\n@exit /b 99\r\n', encoding="utf-8",
    )

    port, seen, thread, srv = _start_stub_server(
        lambda _req: {
            "version": 1,
            "capabilities": ["session-end-source-v1"],
            "result": {"_stderr": "[agent-worktrees] stub-end-note\n"},
        },
    )
    try:
        (home / ".agent-worktrees" / "status-monitor.lock").write_text(
            json.dumps({
                "hook_transport": "tcp",
                "hook_endpoint": f"127.0.0.1:{port}",
                "hook_token": "tok-session-end",
                "hook_capabilities": ["session-end-source-v1"],
            }),
            encoding="utf-8",
        )
        env = _base_env(
            home,
            repo,
            extra={
                "PATH": str(shims) + os.pathsep + os.environ.get("PATH", ""),
                "AGENT_WORKTREES_BIND_PROJECT": "demo",
                "AGENT_WORKTREES_BIND_WORKTREE_ID": "wt-1",
            },
        )
        proc = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-File", str(script_path)],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=env,
            creationflags=NO_WINDOW,
        )
    finally:
        srv.close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert not resolver_marker.exists(), "deregister-session.ps1 entered resolve-runtime.ps1"
    assert not marker.exists(), "deregister-session.ps1 invoked Python despite reachable resident"
    assert "[agent-worktrees] stub-end-note" in proc.stderr
    assert len(seen) == 1
    req = seen[0]
    assert req["version"] == 1
    assert req["token"] == "tok-session-end"
    assert req["kind"] == "sessionEnd"
    assert isinstance(req["deadline"], (int, float))
    payload = req["payload"]
    assert payload["sessionId"] == event["sessionId"]
    meta = payload["_agentWorktrees"]
    assert meta["nativeSource"] == {
        "version": 1,
        "qualified": False,
        "reason": "native-source-unavailable",
    }
    assert meta["environment"] == {
        "AGENT_WORKTREES_BIND_PROJECT": "demo",
        "AGENT_WORKTREES_BIND_WORKTREE_ID": "wt-1",
    }


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
def test_deregister_session_refuses_unqualified_lock_without_python_fallback(
    tmp_path: Path,
) -> None:
    shell = _powershell_executables()
    if not shell:
        pytest.skip("PowerShell unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    script_path, resolver_marker = _copy_payload_with_canary_resolver(tmp_path)
    shims = tmp_path / "shims"
    shims.mkdir()
    marker = shims / "python-invoked"
    (shims / "python.cmd").write_text(
        f'@echo invoked>>"{marker}"\r\n@exit /b 99\r\n', encoding="utf-8",
    )
    (home / ".agent-worktrees" / "status-monitor.lock").write_text(
        json.dumps({
            "hook_transport": "tcp",
            "hook_endpoint": "127.0.0.1:65432",
            "hook_token": "tok-old",
            "hook_capabilities": ["session-lifecycle-v1"],
        }),
        encoding="utf-8",
    )
    env = _base_env(
        home,
        repo,
        extra={"PATH": str(shims) + os.pathsep + os.environ.get("PATH", "")},
    )
    proc = subprocess.run(
        [shell[0], "-NoProfile", "-NonInteractive", "-File", str(script_path)],
        input=json.dumps(event),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        env=env,
        creationflags=NO_WINDOW,
    )
    assert proc.returncode == 0
    assert not resolver_marker.exists()
    assert not marker.exists()
    assert "Resident native sessionEnd is unqualified here." in proc.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
def test_deregister_session_falls_back_to_hook_client_on_resident_fallback(
    tmp_path: Path,
) -> None:
    shell = _powershell_executables()
    if not shell:
        pytest.skip("PowerShell unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    payload_copy = tmp_path / "payload"
    scripts_copy = payload_copy / "scripts"
    scripts_copy.mkdir(parents=True)
    for name in ("deregister-session.ps1", "managed-session.ps1"):
        shutil.copy2(SCRIPTS / name, scripts_copy / name)
    (scripts_copy / "resolve-runtime.ps1").write_text(
        f"$AwPy = '{os.path.abspath(shutil.which('python') or '')}'\n",
        encoding="utf-8",
    )
    fallback_marker = tmp_path / "fallback-ran.json"
    (scripts_copy / "hook_client.py").write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path(r'{fallback_marker}').write_text("
        "json.dumps({'arg': sys.argv[1], 'payload': json.load(sys.stdin)}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    port, seen, thread, srv = _start_stub_server(
        lambda _req: {"version": 1, "fallback": True, "reason": "deadline-expired"},
    )
    try:
        (home / ".agent-worktrees" / "status-monitor.lock").write_text(
            json.dumps({
                "hook_transport": "tcp",
                "hook_endpoint": f"127.0.0.1:{port}",
                "hook_token": "tok-fb",
                "hook_capabilities": ["session-end-source-v1"],
            }),
            encoding="utf-8",
        )
        env = _base_env(home, repo)
        dereg_copy = str(scripts_copy / "deregister-session.ps1")
        proc = subprocess.run(
            [shell[0], "-NoProfile", "-NonInteractive", "-File", dereg_copy],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=env,
            creationflags=NO_WINDOW,
        )
    finally:
        srv.close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert len(seen) == 1
    assert fallback_marker.is_file()
    recorded = json.loads(fallback_marker.read_text(encoding="utf-8"))
    assert recorded["arg"] == "sessionEnd"
    assert recorded["payload"]["sessionId"] == event["sessionId"]


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
def test_deregister_session_rejects_prepared_context_lock_and_falls_back(
    tmp_path: Path,
) -> None:
    shell = _powershell_executables()
    if not shell:
        pytest.skip("PowerShell unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    payload_copy = tmp_path / "payload"
    scripts_copy = payload_copy / "scripts"
    scripts_copy.mkdir(parents=True)
    for name in ("deregister-session.ps1", "managed-session.ps1"):
        shutil.copy2(SCRIPTS / name, scripts_copy / name)
    (scripts_copy / "resolve-runtime.ps1").write_text(
        f"$AwPy = '{os.path.abspath(shutil.which('python') or '')}'\n",
        encoding="utf-8",
    )
    fallback_marker = tmp_path / "fallback-ctx.json"
    (scripts_copy / "hook_client.py").write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path(r'{fallback_marker}').write_text("
        "json.dumps({'arg': sys.argv[1]}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    port, seen, thread, srv = _start_stub_server(
        lambda _req: {"version": 1, "capabilities": ["session-end-source-v1"], "result": {}},
    )
    try:
        (home / ".agent-worktrees" / "status-monitor.lock").write_text(
            json.dumps({
                "hook_transport": "tcp",
                "hook_endpoint": f"127.0.0.1:{port}",
                "hook_token": "tok-ctx",
                "hook_capabilities": ["session-end-source-v1"],
                "installReceipt": str(tmp_path / "install.json"),
            }),
            encoding="utf-8",
        )
        dereg_copy = str(scripts_copy / "deregister-session.ps1")
        proc = subprocess.run(
            [shell[0], "-NoProfile", "-NonInteractive", "-File", dereg_copy],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=_base_env(home, repo),
            creationflags=NO_WINDOW,
        )
    finally:
        srv.close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert seen == []
    assert fallback_marker.is_file()


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
def test_deregister_session_refuses_unqualified_reply_without_python_fallback(
    tmp_path: Path,
) -> None:
    shell = _powershell_executables()
    if not shell:
        pytest.skip("PowerShell unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    script_path, resolver_marker = _copy_payload_with_canary_resolver(tmp_path)
    shims = tmp_path / "shims"
    shims.mkdir()
    marker = shims / "python-invoked"
    (shims / "python.cmd").write_text(
        f'@echo invoked>>"{marker}"\r\n@exit /b 99\r\n', encoding="utf-8",
    )
    port, seen, thread, srv = _start_stub_server(
        lambda _req: {"version": 1, "capabilities": ["session-lifecycle-v1"], "result": {}},
    )
    try:
        (home / ".agent-worktrees" / "status-monitor.lock").write_text(
            json.dumps({
                "hook_transport": "tcp",
                "hook_endpoint": f"127.0.0.1:{port}",
                "hook_token": "tok-reply-old",
                "hook_capabilities": ["session-end-source-v1"],
            }),
            encoding="utf-8",
        )
        env = _base_env(
            home, repo, extra={"PATH": str(shims) + os.pathsep + os.environ.get("PATH", "")},
        )
        proc = subprocess.run(
            [shell[0], "-NoProfile", "-NonInteractive", "-File", str(script_path)],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            env=env,
            creationflags=NO_WINDOW,
        )
    finally:
        srv.close()
        thread.join(timeout=5)

    assert proc.returncode == 0
    assert len(seen) == 1
    assert not resolver_marker.exists()
    assert not marker.exists()
    assert "Resident native sessionEnd is unqualified here." in proc.stderr


@pytest.mark.skipif(os.name != "nt", reason="Windows PowerShell sessionEnd fast-path test")
def test_deregister_session_bounds_stalled_resident_and_falls_back(tmp_path: Path) -> None:
    shell = _powershell_executables()
    if not shell:
        pytest.skip("PowerShell unavailable")
    home, repo, event = _prepare_managed_fixture(tmp_path)
    scripts_copy = tmp_path / "payload-stalled" / "scripts"
    scripts_copy.mkdir(parents=True)
    for name in ("deregister-session.ps1", "managed-session.ps1"):
        shutil.copy2(SCRIPTS / name, scripts_copy / name)
    (scripts_copy / "resolve-runtime.ps1").write_text(
        f"$AwPy = '{os.path.abspath(shutil.which('python') or '')}'\n",
        encoding="utf-8",
    )
    fallback_marker = tmp_path / "fallback-stalled.json"
    (scripts_copy / "hook_client.py").write_text(
        "import json, pathlib, sys\n"
        f"pathlib.Path(r'{fallback_marker}').write_text("
        "json.dumps({'arg': sys.argv[1]}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    release = threading.Event()
    accepted = threading.Event()
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.settimeout(10.0)
    port = int(srv.getsockname()[1])

    def _stall() -> None:
        try:
            conn, _ = srv.accept()
            with conn:
                accepted.set()
                release.wait(10.0)
        except OSError:
            pass

    thread = threading.Thread(target=_stall, daemon=True)
    thread.start()
    try:
        (home / ".agent-worktrees" / "status-monitor.lock").write_text(
            json.dumps({
                "hook_transport": "tcp",
                "hook_endpoint": f"127.0.0.1:{port}",
                "hook_token": "tok-stall",
                "hook_capabilities": ["session-end-source-v1"],
            }),
            encoding="utf-8",
        )
        started = time.monotonic()
        dereg_copy = str(scripts_copy / "deregister-session.ps1")
        proc = subprocess.run(
            [shell[0], "-NoProfile", "-NonInteractive", "-File", dereg_copy],
            input=json.dumps(event),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            env=_base_env(home, repo),
            creationflags=NO_WINDOW,
        )
        elapsed = time.monotonic() - started
    finally:
        release.set()
        srv.close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr
    assert accepted.is_set()
    assert fallback_marker.is_file()
    assert elapsed < 5.0, f"stalled resident held sessionEnd for {elapsed:.2f}s"

