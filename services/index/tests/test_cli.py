from __future__ import annotations

from typing import Any

import importlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from types import ModuleType
import argparse

import pytest
from agent_procutil import no_window_kwargs

from agent_index_service import __version__, composition
from agent_index_service.__main__ import main


@pytest.mark.parametrize("argv", [["--help"], ["--version"], ["serve", "--help"]])
def test_cli_without_site_packages(argv: list[str]) -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    script = (
        f"import sys; sys.path.insert(0, {str(source)!r}); "
        f"from agent_index_service.__main__ import main; main({argv!r})"
    )
    result = subprocess.run(
        [sys.executable, "-S", "-c", script], capture_output=True, text=True,
        timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert "agent-index-service" in result.stdout
    if argv == ["--version"]:
        assert __version__ in result.stdout


def test_import_lightness() -> None:
    source = Path(__file__).resolve().parents[1] / "src"
    script = f"""
import sys
sys.path.insert(0, {str(source)!r})
import agent_index_service.__main__, agent_index_service.composition
for name in ('agent_index', 'fastapi', 'uvicorn', 'pydantic', 'lancedb',
             'numpy', 'torch', 'sentence_transformers', 'yaml'):
    assert name not in sys.modules, name
"""
    result = subprocess.run(
        [sys.executable, "-S", "-c", script], capture_output=True, text=True,
        timeout=15, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr


def test_config_does_not_load_core(config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(composition, "load_core", lambda **kw: pytest.fail("core imported"))
    assert main(["config", "--config", str(config_file)]) == 0
    assert json.loads(capsys.readouterr().out)["valid"] is True


def test_provider_config_reports_syntax_without_loading_a_runtime(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_data["sources"] = [{"name": "example:documents", "type": "provider"}]
    config_file = tmp_path / "provider.yaml"
    config_file.write_text(json.dumps(config_data), encoding="utf-8")
    monkeypatch.setattr(composition, "load_core", lambda **kw: pytest.fail("core imported"))
    monkeypatch.setattr(
        composition, "require_installed_core", lambda **kw: pytest.fail("runtime probed"),
    )
    assert main(["config", "--config", str(config_file)]) == 0
    assert json.loads(capsys.readouterr().out)["sources"] == ["example:documents"]


@pytest.mark.parametrize("verb", ["serve", "start", "deploy"])
def test_unsupported_provider_runtime_refuses_before_owned_effects(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], verb: str,
) -> None:
    from agent_procutil import daemon_instances

    config_data["sources"] = [{"name": "example:documents", "type": "provider"}]
    config_data["store"] = {"layout": "source-aware-v1"}
    config_file = tmp_path / "provider.yaml"
    config_file.write_text(json.dumps(config_data), encoding="utf-8")
    probes: list[bool] = []

    def unsupported(*, provider_sources: bool = False) -> None:
        probes.append(provider_sources)
        raise composition.NativeRuntimeUnavailable("external-provider-source-v1 unavailable")

    monkeypatch.setattr(composition, "require_installed_core", unsupported)
    monkeypatch.setattr(composition, "load_core", lambda **kw: pytest.fail("native core loaded"))
    monkeypatch.setattr(
        daemon_instances, "admit_daemon_instance",
        lambda *args, **kw: pytest.fail("instance admitted before compatibility"),
    )
    assert main([verb, "--config", str(config_file)]) == 2
    assert probes == [True]
    assert not Path(config_data["home"]).exists()
    assert "external-provider-source-v1" in capsys.readouterr().err


def test_provider_compatibility_tracks_actual_callables_and_rollback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_index.indexing import provider_sources as contract

    def indexer() -> None:
        pytest.fail("compatibility executed the indexer")

    def worker() -> None:
        pytest.fail("compatibility executed the worker")

    setattr(indexer, "external_provider_source_versions", (1,))
    setattr(worker, "external_provider_source_versions", (1,))
    core = ModuleType("fixture_core")
    modules: dict[str, Any] = {
        "agent_index.config": SimpleNamespace(SOURCE_MODE_ENV="AGENT_INDEX_SOURCE_MODE"),
        "agent_index.indexing.provider_sources": contract,
        "agent_index.indexing.engine": SimpleNamespace(run_reindex=indexer),
        "agent_index.indexing.worker": SimpleNamespace(run_worker=worker),
        "agent_index.__main__": core,
    }

    def selected(name: str) -> Any:
        assert name in modules, f"unnecessary native dependency import: {name}"
        return modules[name]

    monkeypatch.setattr(composition, "importlib", SimpleNamespace(import_module=selected))
    assert composition.load_core(provider_sources=True) is core
    setattr(worker, "external_provider_source_versions", ())
    with pytest.raises(composition.NativeRuntimeUnavailable, match="external-provider-source-v1"):
        composition.load_core(native=True, provider_sources=True)
    assert composition.load_core() is core
    modules.pop("agent_index.indexing.provider_sources")

    def older(name: str) -> Any:
        if name == "agent_index.indexing.provider_sources":
            raise ModuleNotFoundError("older core has no provider contract", name=name)
        return selected(name)

    monkeypatch.setattr(composition, "importlib", SimpleNamespace(import_module=older))
    with pytest.raises(composition.NativeRuntimeUnavailable, match="external-provider-source-v1"):
        composition.load_core(native=True, provider_sources=True)
    assert composition.load_core() is core


@pytest.mark.parametrize("missing_name", ["fastapi", "lancedb"])
def test_missing_native_is_error(config_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], missing_name: str) -> None:
    real_import = importlib.import_module

    def missing(name: str) -> ModuleType | SimpleNamespace:
        if name == missing_name:
            raise ModuleNotFoundError(f"fixture missing {missing_name}", name=missing_name)
        if name in {"fastapi", "uvicorn", "pydantic", "numpy", "pyarrow", "lancedb"}:
            return SimpleNamespace()
        return real_import(name)

    monkeypatch.setattr(composition, "importlib", SimpleNamespace(import_module=missing))
    assert main(["serve", "--config", str(config_file)]) == 2
    output = capsys.readouterr()
    assert "agent-index-service[native]" in output.err
    assert missing_name in output.err
    assert not output.out


def test_old_core_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        composition, "importlib", SimpleNamespace(import_module=lambda name: SimpleNamespace()),
    )
    with pytest.raises(composition.NativeRuntimeUnavailable, match="compatibility seam"):
        composition.load_core()


@pytest.mark.parametrize("verb", ["serve", "start"])
def test_serve_delegates(config_file: Path, monkeypatch: pytest.MonkeyPatch, verb: str) -> None:
    calls = []
    core = SimpleNamespace(serve=lambda cfg, **kw: calls.append((cfg, kw)))
    monkeypatch.setattr(composition, "load_core", lambda **kw: core)
    assert main([verb, "--config", str(config_file), "--passive"]) == 0
    assert calls[0][0].host == "127.0.0.1"
    assert calls[0][1] == {"passive": True}


def test_deploy_reuses_core_cutover(config_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []
    def deploy(args: argparse.Namespace) -> int:
        calls.append(args)
        return 0

    core = SimpleNamespace(cmd_deploy=deploy)
    monkeypatch.setattr(composition, "load_core", lambda **kw: core)
    monkeypatch.setattr(composition, "require_installed_core", lambda: None)
    assert main(["deploy", "--config", str(config_file),
                 "--health-timeout", "7", "--drain-timeout", "9"]) == 0
    assert calls[0].health_timeout == 7
    assert calls[0].drain_timeout == 9
    assert calls[0].json is True
    assert calls[0].force is False


def test_deploy_requires_same_isolated_core(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: SimpleNamespace(
        returncode=1, stdout="",
    ))
    with pytest.raises(composition.NativeRuntimeUnavailable, match="installed"):
        composition.require_installed_core()


def test_isolated_core_probe_timeout_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    def timeout(*args: Any, **kwargs: Any) -> object:
        raise subprocess.TimeoutExpired("isolated-core-probe", 15)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(composition.NativeRuntimeUnavailable, match="timed out"):
        composition.require_installed_core()


@pytest.mark.parametrize("timeout", ["nan", "inf", "-1", "0"])
def test_bad_deploy_timeout(config_file: Path, timeout: str) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["deploy", "--config", str(config_file), "--health-timeout", timeout])
    assert exc.value.code == 2


def test_status_not_running_is_failure(config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["status", "--config", str(config_file)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "not_running"
    assert payload["invoked_version"] == __version__
