"""Actual selected-runtime negotiation and fresh provider-worker composition."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import sysconfig
import venv
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from agent_procutil import no_window_kwargs

if TYPE_CHECKING:
    from services.index.tests.test_hosted import WarmEngine, warm_engine  # noqa: F401 -- fixture re-export
else:
    from test_hosted import WarmEngine, warm_engine  # noqa: F401 -- fixture re-export

from agent_index_service.composition import core_environment, require_installed_core
from agent_index_service.config import load_config

PROBE = """
import sys
from pathlib import Path
import agent_index,agent_index_service
from agent_index_service.config import load_config
from agent_index_service.composition import core_environment,require_installed_core
assert Path(agent_index.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
assert Path(agent_index_service.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
with core_environment(load_config(Path(sys.argv[1]))):
    require_installed_core(provider_sources=True)
print("provider-runtime-compatible")
"""


def _selected_runtime(root: Path) -> tuple[Path, Path]:
    import agent_index
    import agent_index_service

    venv.EnvBuilder(with_pip=False).create(root)
    packages = Path(sysconfig.get_path("purelib", vars={"base": str(root), "platbase": str(root)}))
    for package in (agent_index, agent_index_service):
        source_file = package.__file__
        assert source_file is not None
        source = Path(source_file).parent
        shutil.copytree(
            source, packages / package.__name__, ignore=shutil.ignore_patterns("__pycache__")
        )
    (packages / "fixture-dependencies.pth").write_text(
        f"import site; site.addsitedir({sysconfig.get_path('purelib')!r})\n",
        encoding="utf-8",
    )
    python = root / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return python, packages / "agent_index"


@pytest.mark.parametrize("redirected", ["stdout", "stderr", "both"])
def test_fresh_provider_runtime_preserves_redirected_caller_streams(
    config_data: dict[str, Any],
    config_file: Path,
    tmp_path: Path,
    redirected: str,
) -> None:
    config_data["sources"] = [{"name": "fixture:documents", "type": "provider"}]
    config_file.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    python, _core = _selected_runtime(tmp_path / "runtime")
    driver = """
import io,sys
from contextlib import ExitStack,redirect_stdout,redirect_stderr
from pathlib import Path
from agent_index_service.config import load_config
from agent_index_service.composition import core_environment,require_installed_core
assert "agent_index.indexing.engine" not in sys.modules
before=(sys.stdout,sys.stderr)
out,err=io.StringIO(),io.StringIO()
with ExitStack() as stack:
    if sys.argv[2] in ("stdout","both"):
        stack.enter_context(redirect_stdout(out))
    if sys.argv[2] in ("stderr","both"):
        stack.enter_context(redirect_stderr(err))
    selected=(sys.stdout,sys.stderr)
    with core_environment(load_config(Path(sys.argv[1]))):
        require_installed_core(provider_sources=True)
    assert sys.stdout is selected[0] and sys.stderr is selected[1]
assert sys.stdout is before[0] and sys.stderr is before[1]
assert not out.closed and not err.closed
print("redirected-provider-runtime-compatible")
"""
    result = subprocess.run(
        [str(python), "-I", "-B", "-c", driver, str(config_file), redirected],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "redirected-provider-runtime-compatible"
    assert not Path(config_data["home"]).exists()


@pytest.mark.parametrize("unsupported", ["missing-contract", "missing-worker", "future-contract"])
def test_selected_runtime_refuses_prior_or_invalid_support_before_effects(
    config_data: dict[str, Any],
    config_file: Path,
    tmp_path: Path,
    unsupported: str,
) -> None:
    config_data["sources"] = [{"name": "fixture:documents", "type": "provider"}]
    config_file.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    home = Path(config_data["home"])
    python, core = _selected_runtime(tmp_path / "runtime")

    def probe() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(python), "-I", "-B", "-c", PROBE, str(config_file)],
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
            **no_window_kwargs(),
        )

    capable = probe()
    assert capable.returncode == 0, capable.stderr
    assert capable.stdout.strip() == "provider-runtime-compatible"
    assert not home.exists()
    selected = (
        core
        / "indexing"
        / ("worker.py" if unsupported == "missing-worker" else "provider_sources.py")
    )
    original = selected.read_text(encoding="utf-8")
    hidden = selected.with_suffix(".fixture-inactive")
    if unsupported == "missing-contract":
        selected.rename(hidden)
    else:
        before, after = (
            ('setattr(run_worker, "external_provider_source_versions", (1,))', "")
            if unsupported == "missing-worker"
            else (
                'CONTRACT_ID = "external-provider-source-v1"',
                'CONTRACT_ID = "external-provider-source-v99"',
            )
        )
        assert original.count(before) == 1
        selected.write_text(original.replace(before, after), encoding="utf-8")
    refused = subprocess.run(
        [
            str(python),
            "-I",
            "-B",
            "-m",
            "agent_index_service",
            "serve",
            "--config",
            str(config_file),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert refused.returncode == 2, refused.stderr
    assert "external-provider-source-v1" in refused.stderr
    assert not home.exists()
    if unsupported == "missing-contract":
        hidden.rename(selected)
    else:
        selected.write_text(original, encoding="utf-8")
    restored = probe()
    assert restored.returncode == 0, restored.stderr
    assert restored.stdout.strip() == "provider-runtime-compatible"
    assert not home.exists()


def test_loaded_support_cannot_mask_an_unsupported_isolated_worker(
    config_data: dict[str, Any],
    config_file: Path,
    tmp_path: Path,
) -> None:
    config_data["sources"] = [{"name": "fixture:documents", "type": "provider"}]
    config_file.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    python, _core = _selected_runtime(tmp_path / "runtime")
    driver = """
import sys
from pathlib import Path
from agent_procutil import daemon_instances
from agent_index_service.config import load_config
from agent_index_service.composition import core_environment,load_core
from agent_index_service.__main__ import main
config = load_config(Path(sys.argv[1]))
with core_environment(config):
    load_core(provider_sources=True)
from agent_index.indexing import worker
assert getattr(worker.run_worker, "external_provider_source_versions", None) == (1,)
path = Path(worker.__file__)
assert path.resolve().is_relative_to(Path(sys.prefix).resolve())
original = path.read_text()
marker = 'setattr(run_worker, "external_provider_source_versions", (1,))'
assert original.count(marker) == 1
path.write_text(original.replace(marker, ""))
def refuse_effects(*args, **kwargs):
    raise AssertionError("instance admission reached before isolated compatibility")
daemon_instances.admit_daemon_instance = refuse_effects
raise SystemExit(main(["serve", "--config", sys.argv[1]]))
"""
    result = subprocess.run(
        [str(python), "-I", "-B", "-c", driver, str(config_file)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        **no_window_kwargs(),
    )
    assert result.returncode == 2, result.stderr
    assert "external-provider-source-v1" in result.stderr
    assert "instance admission reached" not in result.stderr
    assert not Path(config_data["home"]).exists()


def test_host_config_provider_reaches_fresh_default_worker(
    config_data: dict[str, Any],
    config_file: Path,
    tmp_path: Path,
    warm_engine: WarmEngine,
) -> None:
    from agent_index.index_config import IndexConfig
    from agent_index.indexing.state import IndexState
    from agent_index.indexing.task_store import TaskStatus, TaskStore
    from agent_index.store.source_layout import LAYOUT, initialize_source_store

    source = "fixture:documents"
    content = 'def provided():\n    return "host-config fixture"\n'
    provider = tmp_path / "provider.py"
    provider.write_text(
        "import json,sys\n"
        "verb=sys.argv[1]\n"
        "source=sys.argv[sys.argv.index('--source')+1]\n"
        "if verb=='content-current-commit':\n"
        "    result={'commit':'fixture-tip'}\n"
        "elif verb=='content-list-paths':\n"
        "    result={'paths':{source:['provided.py']}}\n"
        "elif verb in ('content-discover','content-discover-changed'):\n"
        f"    result={{'entries':[{{'path':'provided.py','content':{content!r},"
        "'source':source,'language':'python','metadata':{}}]}\n"
        "else:\n"
        "    raise SystemExit(2)\n"
        "print(json.dumps(result))\n",
        encoding="utf-8",
    )
    config_data["sources"] = [{"name": source, "type": "provider"}]
    config_data["engine"] = {"port": warm_engine[0], "mode": "external"}
    config_data["store"] = {"layout": LAYOUT}
    config_data["limits"] = {"indexer_nice": 0}
    config_file.write_text(yaml.safe_dump(config_data), encoding="utf-8")
    config = load_config(config_file)
    directory = config.home / "providers.d"
    directory.mkdir(parents=True)
    (directory / "fixture.json").write_text(
        json.dumps({"source_name": "fixture", "command": [sys.executable, "-I", str(provider)]}),
        encoding="utf-8",
    )
    with core_environment(config):
        os.environ["AGENT_INDEX_CLUSTER_ENABLED"] = "0"
        require_installed_core(provider_sources=True)
        index = IndexConfig()
        tasks = TaskStore(index.data_dir / "tasks.db")
        task = tasks.enqueue(source=source)
        selected = tasks.dequeue_next()
        assert selected is not None and selected.id == task.id
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-m", "agent_index", "index-worker", "--task", task.id],
            cwd=tmp_path,
            env=dict(os.environ),
            capture_output=True,
            text=True,
            timeout=40,
            **no_window_kwargs(),
        )
        assert result.returncode == 0, result.stderr
        finished = tasks.get_task(task.id)
        assert finished is not None and finished.status == TaskStatus.COMPLETE
        assert finished.result_stats is not None and finished.result_stats["chunks_total"] == 1
        store = initialize_source_store(index)
        document = store.get_document(source, "provided.py")
        assert document is not None and document.content == content.rstrip()
        store.register_model(index.model_profiles["code"])
        assert store.get_vector_table("code").count() == 1
        assert IndexState.load(index.state_file).sources[source].last_commit == "fixture-tip"
    assert any(path in {"/embed", "/embed/batch"} for path, _body in warm_engine[1])
