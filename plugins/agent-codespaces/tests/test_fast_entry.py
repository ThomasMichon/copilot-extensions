"""Regression tests for ``agent_codespaces.fast_entry`` early lazy dispatch (#17733)."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from agent_codespaces import fast_entry as entry


@pytest.mark.parametrize("argv", [
    [],
    ["--help"],
    ["-h"],
    ["list"],
    ["pool"],
    ["ssh", "demo"],
    ["version", "--help"],
    ["-v", "version"],
    ["--verbose", "namespace-list"],
    ["-p", "demo", "namespace-list"],
    ["--project", "demo", "namespace-list"],
    ["namespace-list", "--help"],
    ["namespace-list", "extra"],
    ["acp-model-flags", "--help"],
    ["namespace-resolve", "demo"],
])
def test_unselected_forms_decline_without_imports_or_cwd(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("selector performed an effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(builtins, "open", forbidden)
        guarded.setattr(Path, "cwd", forbidden)
        guarded.setattr(builtins, "__import__", forbidden)
        assert entry.select_fast_entry(argv) is None


@pytest.mark.parametrize("argv", [
    ["version"],
    ["acp-model-flags"],
    ["namespace-list"],
])
def test_supported_forms_select_without_eager_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "cwd", lambda: pytest.fail("eager cwd read"))
        guarded.setattr(builtins, "__import__", lambda *a, **k: pytest.fail("eager import"))
        selected = entry.select_fast_entry(argv)
    assert callable(selected)


def _subprocess_env(tmp_path: Path) -> dict[str, str]:
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "AGENT_HOME": str(tmp_path),
    }
    env.pop("COPILOT_EXTENSIONS_CONTEXT", None)
    return env


def test_version_and_acp_model_flags_skip_heavy_modules(tmp_path: Path) -> None:
    code = (
        "import io, sys\n"
        "from contextlib import redirect_stdout\n"
        "from agent_codespaces.fast_entry import console_entry\n"
        "buf = io.StringIO()\n"
        "with redirect_stdout(buf):\n"
        "    rc = console_entry(['version'])\n"
        "assert rc == 0 and buf.getvalue().startswith('agent-codespaces ')\n"
        "buf2 = io.StringIO()\n"
        "with redirect_stdout(buf2):\n"
        "    rc2 = console_entry(['acp-model-flags'])\n"
        "assert rc2 == 0\n"
        "forbidden = (\n"
        "    'agent_codespaces.__main__',\n"
        "    'agent_codespaces.sessions',\n"
        "    'agent_codespaces.pool',\n"
        "    'agent_codespaces.capture_cli',\n"
        "    'agent_codespaces.connect',\n"
        "    'agent_codespaces.lifecycle',\n"
        "    'ssh_manager',\n"
        ")\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'loaded heavy modules: {loaded}'\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_namespace_list_fast_path_skips_main_and_ssh_stack_and_preserves_errors(
    tmp_path: Path,
) -> None:
    code = (
        "import io, json, sys\n"
        "from contextlib import redirect_stdout\n"
        "from agent_codespaces import resolver\n"
        "from agent_codespaces._peer_launch import ContextRefused\n"
        "from agent_codespaces.fast_entry import console_entry\n"
        "async def fake_specs():\n"
        "    return [{'name': 'demo-cs', 'display_name': 'Demo', 'description': 'x', "
        "'icon': 'codespace', 'state': 'available', 'aliases': []}]\n"
        "resolver.list_specs_tolerant = fake_specs\n"
        "buf = io.StringIO()\n"
        "with redirect_stdout(buf):\n"
        "    rc = console_entry(['namespace-list'])\n"
        "assert rc == 0\n"
        "assert json.loads(buf.getvalue())[0]['name'] == 'demo-cs'\n"
        "forbidden = (\n"
        "    'agent_codespaces.__main__',\n"
        "    'agent_codespaces.sessions',\n"
        "    'agent_codespaces.pool',\n"
        "    'agent_codespaces.capture_cli',\n"
        "    'agent_codespaces.codespace_config',\n"
        "    'agent_codespaces.connect',\n"
        "    'ssh_manager',\n"
        ")\n"
        "loaded = [m for m in forbidden if m in sys.modules]\n"
        "assert not loaded, f'loaded heavy modules: {loaded}'\n"
        "async def refuse():\n"
        "    raise ContextRefused('refused-context')\n"
        "resolver.list_specs_tolerant = refuse\n"
        "assert console_entry(['namespace-list']) == 78\n"
        "async def fail_runtime():\n"
        "    raise RuntimeError('inventory failed')\n"
        "resolver.list_specs_tolerant = fail_runtime\n"
        "assert console_entry(['namespace-list']) == 1\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_python_m_version_uses_early_module_exit(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "agent_codespaces", "version"],
        env=_subprocess_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("agent-codespaces ")
    assert json.loads(json.dumps(proc.stdout.strip())).startswith("agent-codespaces ")


def test_acp_model_flags_refuses_malformed_installation_context(tmp_path: Path) -> None:
    env = _subprocess_env(tmp_path)
    env["COPILOT_EXTENSIONS_CONTEXT"] = "not-a-valid-context"
    code = (
        "import sys\n"
        "from agent_codespaces.fast_entry import console_entry\n"
        "rc = console_entry(['acp-model-flags'])\n"
        "assert 'agent_codespaces.__main__' not in sys.modules\n"
        "sys.exit(rc)\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 78, proc.stdout + proc.stderr
    assert proc.stdout == ""
    assert "[BLOCKED]" in proc.stderr


def test_version_maps_resolution_errors_and_interrupts_to_cli_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import types

    from agent_codespaces import source_build

    monkeypatch.setitem(
        sys.modules,
        "agent_codespaces._build_info",
        types.SimpleNamespace(BUILD_INFO={"version": "1.0.0", "commit": "deadbeef"}),
    )

    def raise_runtime(_version: str) -> str:
        raise RuntimeError("broken runtime version")

    monkeypatch.setattr(source_build, "effective_runtime_version", raise_runtime)
    assert entry.console_entry(["version"]) == 1
    assert "ERROR: broken runtime version" in capsys.readouterr().err

    def raise_interrupt(_version: str) -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr(source_build, "effective_runtime_version", raise_interrupt)
    assert entry.console_entry(["version"]) == 130
