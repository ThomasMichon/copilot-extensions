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


@pytest.mark.parametrize("verb", ["serve", "start", "deploy"])
@pytest.mark.parametrize("failure", ["timeout", "output-limit", "cleanup-settled"])
def test_provider_runtime_lookup_failure_is_a_pre_effect_cli_error(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], verb: str, failure: str,
) -> None:
    from agent_procutil import daemon_instances, managed_python
    from agent_procutil.owned_process import OwnedCleanupError, OutputLimitExceeded

    config_data["sources"] = [{"name": "example:documents", "type": "provider"}]
    config_file = tmp_path / "provider.yaml"
    config_file.write_text(json.dumps(config_data), encoding="utf-8")
    cleanup: list[float] = []
    original = {
        "timeout": subprocess.TimeoutExpired("runtime-lookup", 10),
        "output-limit": OutputLimitExceeded("stdout", 65536),
        "cleanup-settled": OwnedCleanupError(None, cleanup_retry=cleanup.append),
    }[failure]

    def failed(*args: Any, **kwargs: Any) -> str:
        raise original

    monkeypatch.setattr(managed_python, "resolve_runtime_python", failed)
    monkeypatch.setattr(composition, "load_core", lambda **kw: None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("isolated probe started"),
    )
    monkeypatch.setattr(
        daemon_instances, "admit_daemon_instance",
        lambda *a, **kw: pytest.fail("instance admitted"),
    )
    assert main([verb, "--config", str(config_file)]) == 2
    output = capsys.readouterr()
    assert "worker runtime lookup failed" in output.err
    assert "Traceback" not in output.err
    assert not output.out
    assert len(cleanup) == (1 if failure == "cleanup-settled" else 0)
    assert composition._runtime_lookup_cleanup is None
    assert not Path(config_data["home"]).exists()


def test_pending_runtime_cleanup_keeps_exact_owner_and_blocks_replacement(
    config_file: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_procutil import daemon_instances, managed_python
    from agent_procutil.owned_process import OwnedCleanupError

    process = SimpleNamespace(pid=12345, returncode=None)
    job = object()
    attempts: list[float] = []
    lookups: list[str] = []
    settled = False

    def cleanup(deadline: float) -> None:
        attempts.append(deadline)
        if not settled:
            raise OSError("fixture cleanup remains pending")

    original = OwnedCleanupError(process, job, cleanup_retry=cleanup, phase="runtime-lookup")

    def failed(python: str, **kwargs: Any) -> str:
        lookups.append(python)
        raise original

    load_core = composition.load_core
    monkeypatch.setattr(composition, "_runtime_lookup_cleanup", None)
    monkeypatch.setattr(managed_python, "resolve_runtime_python", failed)
    monkeypatch.setattr(composition, "load_core", lambda **kw: None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("isolated probe started"),
    )
    monkeypatch.setattr(
        daemon_instances, "admit_daemon_instance",
        lambda *a, **kw: pytest.fail("legacy instance admitted while cleanup pending"),
    )
    for operation in (
        lambda: composition.require_installed_core(provider_sources=True),
        lambda: composition.require_installed_core(provider_sources=True),
        lambda: load_core(native=True),
        lambda: main(["serve", "--config", str(config_file)]),
    ):
        with pytest.raises(OwnedCleanupError) as caught:
            operation()
        assert caught.value is original
        assert caught.value.process is process and caught.value.job is job
        assert composition._runtime_lookup_cleanup is original
    assert len(lookups) == 1
    assert len(attempts) == 4
    settled = True
    composition._settle_runtime_lookup()
    assert len(attempts) == 5
    assert len(lookups) == 1
    assert composition._runtime_lookup_cleanup is None


def test_overlapping_runtime_admission_cannot_replace_pending_cleanup_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from agent_procutil import managed_python
    from agent_procutil.owned_process import OwnedCleanupError

    entered = threading.Event()
    release = threading.Event()
    lookups: list[str] = []
    settled = False

    def cleanup(deadline: float) -> None:
        if not settled:
            raise OSError("fixture owner remains unsettled")

    first = OwnedCleanupError(
        SimpleNamespace(pid=12345, returncode=None), object(), cleanup_retry=cleanup,
    )
    second = OwnedCleanupError(
        SimpleNamespace(pid=12346, returncode=None), object(), cleanup_retry=cleanup,
    )

    def selected(python: str, **kwargs: Any) -> str:
        lookups.append(python)
        if len(lookups) > 1:
            raise second
        entered.set()
        assert release.wait(5), "fixture admission was not released"
        raise first

    monkeypatch.setattr(composition, "_runtime_lookup_cleanup", None)
    monkeypatch.setattr(managed_python, "resolve_runtime_python", selected)
    monkeypatch.setattr(composition, "load_core", lambda **kw: None)
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **kw: pytest.fail("isolated probe started"),
    )
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(composition.require_installed_core, provider_sources=True)
        try:
            assert entered.wait(5), "fixture lookup did not start"
            with pytest.raises(composition.NativeRuntimeUnavailable, match="already in progress"):
                composition.require_installed_core(provider_sources=True)
        finally:
            release.set()
        with pytest.raises(OwnedCleanupError) as caught:
            future.result(timeout=5)
        assert caught.value is first
    assert len(lookups) == 1
    assert composition._runtime_lookup_cleanup is first
    with pytest.raises(OwnedCleanupError) as caught:
        composition.require_installed_core(provider_sources=True)
    assert caught.value is first
    assert composition._runtime_lookup_cleanup is first
    assert len(lookups) == 1
    settled = True
    composition._settle_runtime_lookup()
    assert composition._runtime_lookup_cleanup is None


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


@pytest.mark.parametrize("verb", ["serve", "start", "deploy"])
@pytest.mark.parametrize("pause", ["probe", "lifecycle"])
def test_distinct_embedded_configs_cannot_overlap_environment_or_lifecycle(
    config_data: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    verb: str, pause: str,
) -> None:
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from collections.abc import Iterator

    import agent_index
    from agent_procutil import daemon_instances

    config_data["sources"] = [{"name": "example:documents", "type": "provider"}]
    first = tmp_path / "first.yaml"
    first.write_text(json.dumps(config_data), encoding="utf-8")
    other_data = dict(config_data, home=str(tmp_path / "other-home"))
    other = tmp_path / "other.yaml"
    other.write_text(json.dumps(other_data), encoding="utf-8")
    monkeypatch.setenv("AGENT_INDEX_HOME", "ambient-home")
    monkeypatch.setenv("AGENT_INDEX_EXTRA", "ambient-extra")
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "ambient-cell")
    before = dict(os.environ)
    entered = threading.Event()
    release = threading.Event()
    observed: list[dict[str, str]] = []
    probes: list[str] = []
    lifecycle: list[str] = []

    def boundary(phase: str) -> None:
        assert os.environ["AGENT_INDEX_HOME"] == config_data["home"]
        if pause == phase:
            observed.append(dict(os.environ))
            entered.set()
            assert release.wait(5), "fixture admission was not released"

    def probe(*args: Any, **kwargs: Any) -> SimpleNamespace:
        probes.append(os.environ["AGENT_INDEX_HOME"])
        boundary("probe")
        return SimpleNamespace(returncode=0, stdout=json.dumps([
            agent_index.__file__, "AGENT_INDEX_SOURCE_MODE", composition.PROVIDER_SOURCE_CONTRACT,
        ]))

    def execute(*args: Any, **kwargs: Any) -> None:
        lifecycle.append(os.environ["AGENT_INDEX_HOME"])
        boundary("lifecycle")
        raise ValueError("fixture lifecycle refusal")

    @contextmanager
    def admitted(*args: Any, **kwargs: Any) -> Iterator[None]:
        assert dict(os.environ) == before
        yield

    monkeypatch.setattr(composition, "_worker_python", lambda python: python)
    monkeypatch.setattr(subprocess, "run", probe)
    monkeypatch.setattr(composition, "load_core", lambda **kw: SimpleNamespace(
        serve=execute, cmd_deploy=execute,
    ))
    monkeypatch.setattr(daemon_instances, "admit_daemon_instance", admitted)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(main, [verb, "--config", str(first)])
        try:
            assert entered.wait(5), "fixture boundary did not start"
            assert main([verb, "--config", str(other)]) == 2
            assert dict(os.environ) == observed[0]
            assert not Path(other_data["home"]).exists()
        finally:
            release.set()
        assert future.result(timeout=5) == 2
    assert probes == lifecycle == [config_data["home"]]
    assert dict(os.environ) == before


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
