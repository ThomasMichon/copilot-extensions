"""Regression tests for scaled onboarding preparation/installation budgets and progress."""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

import pytest
from worktree_manager import (
    application_footprints,
    bootstrap_harness,
    main_marketplace,
    promoted_footprint,
    registered_suite,
    runtime_identity,
)
from worktree_manager import harness_onboarding as onboarding
from worktree_manager.runtime_source_update import _preparation_budget_seconds


def test_harness_onboarding_scales_preparation_and_install_budgets_and_logs_phases(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Multi-app onboarding scales preparation --deadline/timeout using
    _preparation_budget_seconds(len(required)) (well beyond 1800s) and scales
    install_prepared timeout by plan size while emitting phase progress lines."""
    commit = "a" * 40
    origin = "https://github.com/example/suite.git"
    root = tmp_path / "footprint"
    selector_path = tmp_path / "install-footprint"
    selector_path.write_bytes(b"new\n")
    slot = root / "apps" / "worktree-manager" / "versions" / "slot"
    slot.mkdir(parents=True)
    (slot / "runtime-source.json").write_text(
        json.dumps({"source_commit": commit}), encoding="utf-8",
    )
    producer = (
        tmp_path
        / "_runtime_assets"
        / "scripts"
        / "runtime-source-tools"
        / "tools"
        / "bootstrap_manager_release.py"
    )
    producer.parent.mkdir(parents=True)
    producer.write_text("", encoding="utf-8")

    roster = {f"app-{i}": ["control"] for i in range(10)}
    expected_prep_budget = _preparation_budget_seconds(len(roster))
    assert expected_prep_budget > 1800.0

    plan_items = tuple(
        application_footprints.Application(
            name=f"app-{i}",
            version="1.0.0",
            source=tmp_path / f"src-{i}",
            root=root / "apps" / f"app-{i}",
            environment="APP_HOME",
            declaration=b"{}",
            dependencies=(),
        )
        for i in range(10)
    )
    observed_runs: list[tuple[list[str], float]] = []
    observed_install: list[float] = []

    def fake_git(_checkout: Path, *args: str) -> str:
        return origin if args[:2] == ("remote", "get-url") else commit

    def fake_run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        timeout = float(options.get("timeout", 0.0))
        observed_runs.append((argv, timeout))
        return subprocess.CompletedProcess(argv, 0)

    def fake_install(command: list[str], *, timeout: float = 1800.0) -> int:
        del command
        observed_install.append(timeout)
        return 0

    before = time.monotonic()
    with patch.object(sys, "prefix", str(tmp_path)), \
            patch.object(onboarding, "__file__", str(tmp_path / "harness_onboarding.py")), \
            patch.object(application_footprints, "_selector_path", return_value=selector_path), \
            patch.object(runtime_identity, "running_application_slot", return_value=slot), \
            patch.object(bootstrap_harness, "_anchor", side_effect=lambda path: path), \
            patch.object(bootstrap_harness, "_git", side_effect=fake_git), \
            patch.object(onboarding, "_asset", return_value=ModuleType("writer")), \
            patch.object(registered_suite, "registrations", return_value=("control", {})), \
            patch.object(registered_suite, "required_applications", return_value=roster), \
            patch.object(registered_suite, "registered_plan", return_value=plan_items), \
            patch.object(onboarding, "install_prepared", side_effect=fake_install), \
            patch.object(promoted_footprint, "validate_promoted_commit"), \
            patch.object(main_marketplace, "sync_main_marketplace_from_checkout"), \
            patch.object(subprocess, "run", side_effect=fake_run):
        code = onboarding.main([
            "--root", str(root),
            "--srcroot", str(tmp_path / "src"),
            "--source-checkout", str(tmp_path / "control"),
            "--source-commit", commit,
            "--stage",
        ])

    assert code == 0
    assert len(observed_runs) == 2
    _marketplace_argv, _marketplace_timeout = observed_runs[0]
    suite_argv, suite_timeout = observed_runs[1]
    assert "--deadline" in suite_argv
    passed_deadline = float(suite_argv[suite_argv.index("--deadline") + 1])
    assert passed_deadline >= before + expected_prep_budget - 5.0
    assert suite_timeout >= expected_prep_budget - 10.0
    assert observed_install == [min(5400.0, max(1800.0, 600.0 + 360.0 * len(plan_items)))]

    out = capsys.readouterr().out
    for marker in (
        "[onboarding] phase: marketplace",
        "[onboarding] phase: roster",
        "[onboarding] phase: preparation (10 application(s)",
        "[onboarding] phase: planning",
        "[onboarding] phase: installation (10 application(s))",
    ):
        assert marker in out


def test_install_prepared_forwards_scaled_timeout_to_application_footprints() -> None:
    """install_prepared() passes --timeout <budget> to worktree_manager.application_footprints
    so both the parent wait and the child installation/TrustedRunner deadline match."""
    captured: list[tuple[list[str], float]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured.append((argv, float(kwargs["timeout"])))
        return subprocess.CompletedProcess(argv, 0)

    with patch.object(subprocess, "run", side_effect=fake_run):
        assert onboarding.install_prepared(["/tmp/fp", "--apply"], timeout=4200.0) == 0

    assert len(captured) == 1
    argv, parent_timeout = captured[0]
    assert parent_timeout == 4200.0
    assert "--timeout" in argv
    assert argv[argv.index("--timeout") + 1] == "4200.0"


def test_post_install_marketplace_sync_gets_fresh_deadline_after_long_prep_and_install(
    tmp_path: Path,
) -> None:
    """When preparation + installation advance past the preparation deadline while
    staying within the 7200s onboarding ceiling, post-install marketplace sync
    receives its own live bounded deadline and overlay refresh still runs."""
    commit = "b" * 40
    origin = "https://github.com/example/suite.git"
    root = tmp_path / "footprint"
    selector_path = tmp_path / "install-footprint"
    selector_path.write_bytes(b"new\n")
    slot = root / "apps" / "worktree-manager" / "versions" / "slot"
    slot.mkdir(parents=True)
    (slot / "runtime-source.json").write_text(
        json.dumps({"source_commit": commit}), encoding="utf-8",
    )
    producer = (
        tmp_path
        / "_runtime_assets"
        / "scripts"
        / "runtime-source-tools"
        / "tools"
        / "bootstrap_manager_release.py"
    )
    producer.parent.mkdir(parents=True)
    producer.write_text("", encoding="utf-8")

    roster = {"agent-worktrees": ["control"], "agent-dispatch": ["control"]}
    plan_items = (
        application_footprints.Application(
            name="agent-worktrees",
            version="1.0.0",
            source=tmp_path / "src-aw",
            root=root / "apps" / "agent-worktrees",
            environment="AGENT_WORKTREES_ROOT",
            declaration=b"{}",
            dependencies=(),
        ),
    )
    clock = [1000.0]
    sync_deadlines: list[float] = []
    refreshed: list[bool] = []

    def fake_git(_checkout: Path, *args: str) -> str:
        return origin if args[:2] == ("remote", "get-url") else commit

    def fake_run(argv: list[str], **_options: Any) -> subprocess.CompletedProcess[str]:
        if "--marketplace" not in argv:
            # Simulate a 2100s preparation phase (near the 2220s 2-app prep budget).
            clock[0] += 2100.0
        return subprocess.CompletedProcess(argv, 0)

    def fake_install(_command: list[str], *, timeout: float = 1800.0) -> int:
        del timeout
        # Simulate a 1500s installation phase, pushing clock to 4600s (well past prep_deadline ~3220s,
        # but well inside onboarding_ceiling = 1000 + 7200 = 8200s).
        clock[0] += 1500.0
        return 0

    def fake_sync(
        _checkout: Path, _commit: str, *, suite_root: Path, deadline: float,
        source_repo: str | None = None,
    ) -> None:
        del suite_root
        assert source_repo == "https://github.com/example/suite"
        sync_deadlines.append(deadline)

    def fake_refresh(*_args: Any, **_kwargs: Any) -> None:
        refreshed.append(True)

    with patch.object(time, "monotonic", side_effect=lambda: clock[0]), \
            patch.object(sys, "prefix", str(tmp_path)), \
            patch.object(onboarding, "__file__", str(tmp_path / "harness_onboarding.py")), \
            patch.object(application_footprints, "_selector_path", return_value=selector_path), \
            patch.object(runtime_identity, "running_application_slot", return_value=slot), \
            patch.object(bootstrap_harness, "_anchor", side_effect=lambda path: path), \
            patch.object(bootstrap_harness, "_git", side_effect=fake_git), \
            patch.object(onboarding, "_asset", return_value=ModuleType("writer")), \
            patch.object(registered_suite, "registrations", return_value=("control", {})), \
            patch.object(registered_suite, "required_applications", return_value=roster), \
            patch.object(registered_suite, "registered_plan", return_value=plan_items), \
            patch.object(onboarding, "install_prepared", side_effect=fake_install), \
            patch.object(promoted_footprint, "validate_promoted_commit"), \
            patch.object(promoted_footprint, "resolve_promoted_footprint_override_path", return_value=None), \
            patch.object(main_marketplace, "sync_main_marketplace_from_checkout", side_effect=fake_sync), \
            patch.object(onboarding, "_refresh_onboarded_overlays", side_effect=fake_refresh), \
            patch.object(subprocess, "run", side_effect=fake_run):
        code = onboarding.main([
            "--root", str(root),
            "--srcroot", str(tmp_path / "src"),
            "--source-checkout", str(tmp_path / "control"),
            "--source-commit", commit,
        ])

    assert code == 0
    assert len(sync_deadlines) == 1
    assert sync_deadlines[0] == pytest.approx(clock[0] + onboarding.FINALIZATION_SYNC_BUDGET_S)
    assert sync_deadlines[0] > clock[0]
    assert refreshed == [True]


def test_nested_application_footprints_streams_live_progress_past_driver_idle_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """application_footprints.main() tails the admitted request log live during
    run_explicit() and run_phase(stream_output=True) relays callback progress live,
    so a nested installation lasting longer than driver.py's idle_timeout stays
    alive and completes cleanly."""
    import importlib.util
    import io

    kit = Path(__file__).resolve().parents[2]
    driver_path = kit / "install" / "new-footprint" / "driver.py"
    spec = importlib.util.spec_from_file_location("_bootstrap_driver_test", driver_path)
    assert spec is not None and spec.loader is not None
    bootstrap_driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap_driver)

    # Create a minimal valid footprint dir so application_footprints.main() reaches run_explicit().
    footprint = tmp_path / "fp"
    app_dir = footprint / "apps" / "sample"
    (app_dir / "bin").mkdir(parents=True)
    (app_dir / "application.json").write_text(
        json.dumps({
            "name": "sample",
            "commands": ["sample"],
            "root_environment": "SAMPLE_ROOT",
            "construction": {"runtime_version": "1.0.0"},
        }),
        encoding="utf-8",
    )
    (app_dir / "pyproject.toml").write_text(
        '[project]\nname = "sample"\nversion = "1.0.0"\n', encoding="utf-8",
    )
    (app_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (app_dir / "bin" / "setup.ps1").write_text("exit 0\n", encoding="utf-8")
    (app_dir / "bin" / "setup.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (footprint / "footprint.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.application-footprint",
            "version": 1,
            "apps": [{"name": "sample", "version": "1.0.0", "dependencies": []}],
        }),
        encoding="utf-8",
    )

    child_script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from types import SimpleNamespace\n"
        "from unittest.mock import patch\n"
        "import update_driver\n"
        "from worktree_manager import application_footprints as fp\n"
        "from worktree_manager.application_install_phase import run_phase\n"
        "log_path = Path(sys.argv[2])\n"
        "def fake_run_explicit(spec, *, runner, on_admitted=None):\n"
        "    del spec, runner\n"
        "    req = SimpleNamespace(id='req-1', log_path=log_path, state='running', exit_code=None)\n"
        "    if on_admitted is not None:\n"
        "        on_admitted(req)\n"
        "    for i in range(1, 9):\n"
        "        with log_path.open('a', encoding='utf-8') as f:\n"
        "            f.write(f'install-progress-{i}\\n')\n"
        "            f.flush()\n"
        "        time.sleep(0.45)\n"
        "    return SimpleNamespace(id='req-1', log_path=log_path, state='completed', exit_code=0)\n"
        "def fake_wait(req_id, *, output=None):\n"
        "    assert output is None, 'already tailed live'\n"
        "    return SimpleNamespace(id=req_id, state='completed', exit_code=0)\n"
        "with patch.object(update_driver, 'borrowed_custody', return_value=None), \\\n"
        "        patch.object(update_driver, 'runtime_command', return_value=(['py'], {})), \\\n"
        "        patch.object(update_driver, 'run_explicit', side_effect=fake_run_explicit), \\\n"
        "        patch.object(update_driver, 'wait', side_effect=fake_wait):\n"
        "    rc = fp.main([sys.argv[1], '--apps-root', sys.argv[3], '--apply'])\n"
        "raise SystemExit(rc)\n"
    )
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    started = time.monotonic()
    bootstrap_driver.run(
        sys.executable, "-I", "-B", "-c", child_script,
        str(footprint), str(tmp_path / "req.log"), str(tmp_path / "installed"),
        stage="onboarding",
        idle_timeout=2.5,
        wall_timeout=15.0,
        poll_interval=0.05,
    )
    elapsed = time.monotonic() - started
    captured = out_stream.getvalue()
    assert elapsed >= 3.0
    for i in range(1, 9):
        assert f"install-progress-{i}" in captured


def test_run_owned_output_fds_relays_live_progress_before_setup_completion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing live output_fds to installer_engine_process.run_owned() (the path
    used by application_footprints.install()) streams child progress BEFORE the
    setup process exits, keeping driver.py's idle watchdog alive past idle_timeout."""
    import importlib.util
    import io

    kit = Path(__file__).resolve().parents[2]
    driver_path = kit / "install" / "new-footprint" / "driver.py"
    spec = importlib.util.spec_from_file_location("_bootstrap_driver_live_test", driver_path)
    assert spec is not None and spec.loader is not None
    bootstrap_driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap_driver)

    installer_engine_dir = str(kit / "libs" / "installer-engine")
    child_script = (
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {installer_engine_dir!r})\n"
        "import agent_procutil\n"
        "import installer_engine_process as iep\n"
        "from worktree_manager.application_footprints import _live_output_fds\n"
        "live_fds = _live_output_fds()\n"
        "assert 'stdout' in live_fds\n"
        "setup_code = (\n"
        "    'import time\\n'\n"
        "    'for i in range(1, 6):\\n'\n"
        "    '    print(f\"setup-live-{i}\", flush=True)\\n'\n"
        "    '    time.sleep(0.45)\\n'\n"
        ")\n"
        "res = iep.run_owned(\n"
        "    [sys.executable, '-I', '-B', '-c', setup_code],\n"
        "    cwd=Path(sys.argv[1]), env=dict(), timeout=15.0, deadline=time.monotonic() + 15.0,\n"
        "    procutil=agent_procutil, construction_fd=None, output_fds=live_fds,\n"
        ")\n"
        "raise SystemExit(res.returncode)\n"
    )
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    started = time.monotonic()
    bootstrap_driver.run(
        sys.executable, "-I", "-B", "-c", child_script, str(tmp_path),
        stage="onboarding",
        idle_timeout=1.4,
        wall_timeout=15.0,
        poll_interval=0.05,
    )
    elapsed = time.monotonic() - started
    captured = out_stream.getvalue()
    assert elapsed >= 2.0
    for i in range(1, 6):
        assert f"setup-live-{i}" in captured


@pytest.mark.parametrize(
    ("relayed", "expect_out", "expect_err"),
    [
        (("stdout",), False, True),
        (("stderr",), True, False),
    ],
)
def test_run_phase_replays_only_non_relayed_stream(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    relayed: tuple[str, ...],
    expect_out: bool,
    expect_err: bool,
) -> None:
    """When only one stream has a live OS descriptor (e.g. stdout-only or
    stderr-only), run_phase() suppresses only the relayed stream and still
    replays captured output from the non-relayed stream."""
    from worktree_manager.application_install_phase import run_phase

    app = application_footprints.Application(
        name="sample",
        version="1.0.0",
        source=tmp_path / "src",
        root=tmp_path / "apps" / "sample",
        environment="SAMPLE_ROOT",
        declaration=b"{}",
        dependencies=(),
    )

    def fail() -> subprocess.CompletedProcess[str]:
        raise subprocess.CalledProcessError(
            7, "setup", output="captured-stdout-line", stderr="captured-stderr-line",
        )

    with pytest.raises(subprocess.CalledProcessError):
        run_phase((app,), "activate", lambda _: fail, streamed_streams=relayed)

    captured = capsys.readouterr()
    assert ("captured-stdout-line" in captured.out) is expect_out
    assert ("captured-stderr-line" in captured.err) is expect_err


@pytest.mark.parametrize(
    ("descriptor_mode", "expect_relayed"),
    [
        ("stdout-only", ()),
        ("stderr-only", ("stdout", "stderr")),
    ],
)
def test_windows_retained_runner_partial_descriptors_match_replay_suppression(
    tmp_path: Path,
    descriptor_mode: str,
    expect_relayed: tuple[str, ...],
) -> None:
    """On the retained Windows guardian runner, both stdout and stderr route
    through guardian stderr only when 'stderr' is in output_fds. Verify both
    _relayed_streams() classification and actual retained run_owned() behavior."""
    live_fds = {"stdout": 1} if descriptor_mode == "stdout-only" else {"stderr": 2}
    assert application_footprints._relayed_streams(live_fds, windows_retained=True) == expect_relayed

    if sys.platform != "win32":
        return

    kit = Path(__file__).resolve().parents[2]
    installer_engine_dir = str(kit / "libs" / "installer-engine")
    versioned_runtime_dir = str(kit / "libs" / "versioned-runtime")
    for path_str in (installer_engine_dir, versioned_runtime_dir):
        if path_str not in sys.path:
            sys.path.insert(0, path_str)
    import agent_procutil
    import installer_engine_process as iep
    import versioned_runtime

    runtime_root = tmp_path / "app-root"
    runtime_root.mkdir()
    version = "1.0.0"
    (runtime_root / "versions" / version).mkdir(parents=True)
    relay_file = tmp_path / f"{descriptor_mode}.relay.log"
    child_code = (
        "import sys; print('retained-out-marker', flush=True); "
        "print('retained-err-marker', file=sys.stderr, flush=True)"
    )
    with versioned_runtime.retention_custody(
        runtime_root, version, require_installed=False, timeout=10.0,
    ) as (_slot, construction_fd), relay_file.open("wb") as sink:
        partial_fds = (
            {"stdout": sink.fileno()} if descriptor_mode == "stdout-only"
            else {"stderr": sink.fileno()}
        )
        result = iep.run_owned(
            [sys.executable, "-I", "-B", "-c", child_code],
            cwd=tmp_path,
            env={},
            timeout=15.0,
            deadline=time.monotonic() + 15.0,
            procutil=agent_procutil,
            construction_fd=construction_fd,
            runtime_root=runtime_root,
            runtime_version=version,
            runtime_path=Path(versioned_runtime.__file__),
            output_fds=partial_fds,
        )
    relayed_text = relay_file.read_text(encoding="utf-8", errors="replace")
    suppressed = set(application_footprints._relayed_streams(partial_fds, windows_retained=True))
    replayed_out = "" if "stdout" in suppressed else (result.stdout or "")
    replayed_err = "" if "stderr" in suppressed else (result.stderr or "")
    combined = relayed_text + replayed_out + replayed_err
    assert combined.count("retained-out-marker") == 1
    assert combined.count("retained-err-marker") == 1


def _load_bootstrap_driver(name: str) -> ModuleType:
    import importlib.util

    kit = Path(__file__).resolve().parents[2]
    driver_path = kit / "install" / "new-footprint" / "driver.py"
    spec = importlib.util.spec_from_file_location(name, driver_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _write_onboarding_harness_fixture(
    tmp_path: Path, producer_source: str,
) -> tuple[Path, Path, str]:
    commit = "c" * 40
    root = tmp_path / "footprint"
    (tmp_path / "install-footprint").write_bytes(b"new\n")
    slot = root / "apps" / "worktree-manager" / "versions" / "slot"
    slot.mkdir(parents=True)
    (slot / "runtime-source.json").write_text(
        json.dumps({"source_commit": commit}), encoding="utf-8",
    )
    producer = (
        tmp_path
        / "_runtime_assets"
        / "scripts"
        / "runtime-source-tools"
        / "tools"
        / "bootstrap_manager_release.py"
    )
    producer.parent.mkdir(parents=True)
    producer.write_text(producer_source, encoding="utf-8")
    return root, slot, commit


def _onboarding_driver_child_script() -> str:
    return (
        "import sys\n"
        "from pathlib import Path\n"
        "from types import ModuleType\n"
        "from unittest.mock import patch\n"
        "from worktree_manager import (\n"
        "    application_footprints, bootstrap_harness, harness_onboarding as onboarding,\n"
        "    main_marketplace, promoted_footprint, registered_suite, runtime_identity,\n"
        ")\n"
        "base = Path(sys.argv[1])\n"
        "root = Path(sys.argv[2])\n"
        "slot = Path(sys.argv[3])\n"
        "commit = sys.argv[4]\n"
        "origin = 'https://github.com/example/suite.git'\n"
        "roster = {f'app-{i}': ['control'] for i in range(4)}\n"
        "def fake_git(_checkout, *args):\n"
        "    return origin if args[:2] == ('remote', 'get-url') else commit\n"
        "with patch.object(sys, 'prefix', str(base)), \\\n"
        "        patch.object(onboarding, '__file__', str(base / 'harness_onboarding.py')), \\\n"
        "        patch.object(application_footprints, '_selector_path', return_value=base / 'install-footprint'), \\\n"
        "        patch.object(runtime_identity, 'running_application_slot', return_value=slot), \\\n"
        "        patch.object(bootstrap_harness, '_anchor', side_effect=lambda p: p), \\\n"
        "        patch.object(bootstrap_harness, '_git', side_effect=fake_git), \\\n"
        "        patch.object(onboarding, '_asset', return_value=ModuleType('writer')), \\\n"
        "        patch.object(registered_suite, 'registrations', return_value=('control', {})), \\\n"
        "        patch.object(registered_suite, 'required_applications', return_value=roster), \\\n"
        "        patch.object(registered_suite, 'registered_plan', return_value=()), \\\n"
        "        patch.object(onboarding, 'install_prepared', return_value=0), \\\n"
        "        patch.object(promoted_footprint, 'validate_promoted_commit'), \\\n"
        "        patch.object(main_marketplace, 'sync_main_marketplace_from_checkout'):\n"
        "    rc = onboarding.main([\n"
        "        '--root', str(root), '--srcroot', str(base / 'src'),\n"
        "        '--source-checkout', str(base / 'control'),\n"
        "        '--source-commit', commit, '--stage',\n"
        "    ])\n"
        "raise SystemExit(rc)\n"
    )


def test_harness_onboarding_produce_and_install_stream_progress_under_no_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Real produce() and install_prepared() subprocesses spawned with Windows
    CREATE_NO_WINDOW must preserve inherited stdout/stderr pipes so live
    [prepare] progress reaches driver.py past idle_timeout."""
    import io

    bootstrap_driver = _load_bootstrap_driver("_bootstrap_driver_produce_progress")
    producer_source = (
        "import sys, time\n"
        "if '--marketplace' in sys.argv:\n"
        "    raise SystemExit(0)\n"
        "apps = [sys.argv[i + 1] for i, a in enumerate(sys.argv) if a == '--component']\n"
        "for idx, name in enumerate(apps, start=1):\n"
        "    print(f'[prepare] ({idx}/{len(apps)}) {name}', file=sys.stderr, flush=True)\n"
        "    time.sleep(0.55)\n"
        "    print(f'[prepare] ({idx}/{len(apps)}) {name}: ready', file=sys.stderr, flush=True)\n"
        "print(f'[prepare] exporting footprint ({len(apps)} application(s))', "
        "file=sys.stderr, flush=True)\n"
    )
    root, slot, commit = _write_onboarding_harness_fixture(tmp_path, producer_source)
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    started = time.monotonic()
    bootstrap_driver.run(
        sys.executable, "-I", "-B", "-c", _onboarding_driver_child_script(),
        str(tmp_path), str(root), str(slot), commit,
        stage="onboarding",
        idle_timeout=1.4,
        wall_timeout=15.0,
        poll_interval=0.05,
    )
    elapsed = time.monotonic() - started
    err_text = err_stream.getvalue()
    out_text = out_stream.getvalue()
    assert elapsed >= 2.0
    assert "[onboarding] phase: preparation (4 application(s)" in out_text
    for idx in range(1, 5):
        assert f"[prepare] ({idx}/4) app-{idx - 1}" in err_text
        assert f"[prepare] ({idx}/4) app-{idx - 1}: ready" in err_text
    assert "[prepare] exporting footprint (4 application(s))" in err_text

    # Also verify install_prepared() preserves redirected stdout under CREATE_NO_WINDOW.
    install_out = io.StringIO()
    install_err = io.StringIO()
    monkeypatch.setattr(sys, "stdout", install_out)
    monkeypatch.setattr(sys, "stderr", install_err)
    bootstrap_driver.run(
        sys.executable, "-I", "-B", "-c",
        "from worktree_manager import harness_onboarding as ho; "
        "raise SystemExit(ho.install_prepared(['--help'], timeout=15.0))",
        stage="onboarding",
        idle_timeout=5.0,
        wall_timeout=15.0,
        poll_interval=0.05,
    )
    assert "--apps-root" in install_out.getvalue()


def test_harness_onboarding_produce_silent_stall_triggers_timeout_and_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A genuinely stalled silent produce() child must still hit driver.py's
    bounded idle_timeout and clean up owned grandchild processes."""
    import io

    from agent_procutil._daemon_instance_identity import birth_identity

    bootstrap_driver = _load_bootstrap_driver("_bootstrap_driver_produce_stall")
    pid_file = tmp_path / "grandchild.json"
    producer_source = (
        "import json, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "from agent_procutil._daemon_instance_identity import birth_identity\n"
        "if '--marketplace' in sys.argv:\n"
        "    raise SystemExit(0)\n"
        f"pid_file = Path({str(pid_file)!r})\n"
        "grand = subprocess.Popen(\n"
        "    [sys.executable, '-I', '-B', '-c', 'import time; time.sleep(120)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        "    creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),\n"
        ")\n"
        "pid_file.write_text(\n"
        "    json.dumps({'pid': grand.pid, 'birth': birth_identity(grand.pid)}),\n"
        "    encoding='utf-8',\n"
        ")\n"
        "time.sleep(120)\n"
    )
    root, slot, commit = _write_onboarding_harness_fixture(tmp_path, producer_source)
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    started = time.monotonic()
    with pytest.raises(bootstrap_driver.BootstrapStageTimeout) as exc_info:
        bootstrap_driver.run(
            sys.executable, "-I", "-B", "-c", _onboarding_driver_child_script(),
            str(tmp_path), str(root), str(slot), commit,
            stage="onboarding",
            idle_timeout=1.2,
            wall_timeout=15.0,
            poll_interval=0.05,
        )
    elapsed = time.monotonic() - started
    assert exc_info.value.stage == "onboarding"
    assert exc_info.value.reason == "stalled"
    assert elapsed < 8.0
    assert pid_file.is_file()
    pid_info = json.loads(pid_file.read_text(encoding="utf-8"))
    grand_pid = int(pid_info["pid"])
    grand_birth = str(pid_info["birth"])

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            current_birth = birth_identity(grand_pid)
        except ProcessLookupError:
            break
        if current_birth != grand_birth:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"grandchild PID {grand_pid} survived stalled produce() cleanup")


def test_frozen_prepare_profiles_relays_per_component_progress_past_driver_idle_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Frozen _prepare_profiles() captures the profile worker's stdout/stderr,
    so it must relay real per-component milestones live to stderr across the
    worker boundary while keeping JSON stdout intact past driver.py's idle_timeout."""
    import io

    kit = Path(__file__).resolve().parents[2]
    tools_dir = str(kit / "tools")
    bootstrap_driver = _load_bootstrap_driver("_bootstrap_driver_frozen_profiles")
    worker_script = tmp_path / "fake_profile_worker.py"
    worker_script.write_text(
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "out = Path(args[args.index('--output') + 1])\n"
        "components = json.loads(args[args.index('--application-components') + 1])\n"
        "snapshots = {}\n"
        "for name in components:\n"
        "    comp_dir = out / name\n"
        "    comp_dir.mkdir(parents=True, exist_ok=True)\n"
        "    time.sleep(0.55)\n"
        "    (comp_dir / 'pylock.toml').write_text('version = 1\\n', encoding='utf-8')\n"
        "    time.sleep(0.55)\n"
        "    snap = comp_dir / 'snapshot'\n"
        "    snap.mkdir()\n"
        "    (comp_dir / 'registry-lock.json').write_text('{}', encoding='utf-8')\n"
        "    snapshots[name] = str(snap)\n"
        "print(json.dumps(snapshots, sort_keys=True))\n",
        encoding="utf-8",
    )
    child_script = (
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "from unittest.mock import patch\n"
        f"sys.path.insert(0, {tools_dir!r})\n"
        "import build_toolchain_lock, local_install_source, source_preparation_process\n"
        "out = Path(sys.argv[1])\n"
        "worker = sys.argv[2]\n"
        "orig_run = source_preparation_process.run\n"
        "def redirected_run(argv, **kwargs):\n"
        "    patched = [argv[0], worker, *argv[2:]]\n"
        "    return orig_run(patched, **kwargs)\n"
        "print('[prepare] starting frozen profile batch', file=sys.stderr, flush=True)\n"
        "with patch.object(build_toolchain_lock, '_query_marker_environment', return_value={}), \\\n"
        "        patch.object(source_preparation_process, 'run', side_effect=redirected_run):\n"
        "    snaps = local_install_source._prepare_profiles(\n"
        "        out / 'built', {'projects': {}}, out, ('app-a', 'app-b', 'app-c'),\n"
        "        {}, None, uv='uv', deadline=time.monotonic() + 20.0,\n"
        "    )\n"
        "print(json.dumps(snaps, sort_keys=True))\n"
    )
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    started = time.monotonic()
    bootstrap_driver.run(
        sys.executable, "-I", "-B", "-c", child_script,
        str(tmp_path / "frozen"), str(worker_script),
        stage="onboarding",
        idle_timeout=2.0,
        wall_timeout=20.0,
        poll_interval=0.05,
    )
    elapsed = time.monotonic() - started
    assert elapsed >= 3.0
    parsed = json.loads(out_stream.getvalue())
    assert set(parsed) == {"app-a", "app-b", "app-c"}
    err_text = err_stream.getvalue()
    for idx, name in enumerate(("app-a", "app-b", "app-c"), start=1):
        assert f"[prepare] ({idx}/3) {name}" in err_text
        assert f"[prepare] ({idx}/3) {name}: lock resolved" in err_text
        assert f"[prepare] ({idx}/3) {name}: ready" in err_text


def test_harness_onboarding_produce_failure_streams_stderr_and_preserves_nonzero_exit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing produce() child must stream its stderr diagnostic live through
    Windows CREATE_NO_WINDOW and propagate a non-zero exit code."""
    import io

    bootstrap_driver = _load_bootstrap_driver("_bootstrap_driver_produce_fail")
    producer_source = (
        "import sys\n"
        "if '--marketplace' in sys.argv:\n"
        "    raise SystemExit(0)\n"
        "print('synthetic-prepare-failure-detail', file=sys.stderr, flush=True)\n"
        "raise SystemExit(7)\n"
    )
    root, slot, commit = _write_onboarding_harness_fixture(tmp_path, producer_source)
    out_stream = io.StringIO()
    err_stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out_stream)
    monkeypatch.setattr(sys, "stderr", err_stream)

    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        bootstrap_driver.run(
            sys.executable, "-I", "-B", "-c", _onboarding_driver_child_script(),
            str(tmp_path), str(root), str(slot), commit,
            stage="onboarding",
            idle_timeout=5.0,
            wall_timeout=15.0,
            poll_interval=0.05,
        )
    assert exc_info.value.returncode != 0
    assert "synthetic-prepare-failure-detail" in err_stream.getvalue()

