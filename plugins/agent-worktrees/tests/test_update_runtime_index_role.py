"""The update planner's Index role probe runs in-process without spawning Python."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from agent_worktrees import update_runtime_plan


def test_index_role_resolution_runs_in_process_and_prefers_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tmp_path / "agent-index"
    (payload / "scripts").mkdir(parents=True)
    host, client = tmp_path / "host", tmp_path / "client"
    host.mkdir()
    client.mkdir()
    (payload / "scripts" / "resolve-activation-role.py").write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--repo', required=True)\n"
        "p.add_argument('--machine', required=True)\n"
        "a = p.parse_args()\n"
        f"print('host' if pathlib.Path(a.repo).resolve() == pathlib.Path({str(host)!r}).resolve() else 'client')\n",
        encoding="utf-8",
    )

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during preflight: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    selected = update_runtime_plan._index_repository(
        payload, client, (client, host), {"AGENT_INDEX_MACHINE": "fixture"},
    )
    assert selected == host.resolve()


def test_vault_inactive_runs_in_process_without_spawning_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload = tmp_path / "agent-vault"
    project = tmp_path / "repo"
    (payload / "scripts").mkdir(parents=True)
    project.mkdir()
    (payload / "scripts" / "runtime-activation.py").write_text(
        "import json, os\n"
        "state = 'configured' if os.environ.get('TEST_VAULT_ENABLED') == '1' else 'configuration-empty'\n"
        "print(json.dumps({'schema': 'copilot-extensions.module-readiness', 'version': 1, "
        "'module': 'agent-vault/runtime', 'state': state}))\n"
        "raise SystemExit(0 if state == 'configured' else 2)\n",
        encoding="utf-8",
    )

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during vault preflight: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    assert update_runtime_plan._vault_inactive(payload, project, {"TEST_VAULT_ENABLED": "0"}) is True
    assert update_runtime_plan._vault_inactive(payload, project, {"TEST_VAULT_ENABLED": "1"}) is False


def test_runtime_footprint_current_verifies_slot_in_process_without_spawning_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import os
    import shutil

    payload = tmp_path / "agent-example"
    scripts = payload / "scripts"
    scripts.mkdir(parents=True)
    src_vr = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    for helper in src_vr.glob("versioned_runtime*.py"):
        shutil.copyfile(helper, scripts / helper.name)

    root = tmp_path / "runtime"
    slot = root / "versions" / "1.2.3"
    py = slot / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    py.mkdir(parents=True)
    (py / ("python.exe" if os.name == "nt" else "python")).write_bytes(b"fixture")
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": "1.2.3", "completed_at": "2026-12-29T00:00:00Z", "pid": 42}),
        encoding="utf-8",
    )
    (root / "deploy-manifest.json").write_text(
        json.dumps({"schema_version": 3, "runtime_version": "1.2.3", "source": {"version": "1.2.3"}}),
        encoding="utf-8",
    )
    (root / "current-version").write_text("1.2.3\n", encoding="utf-8")

    def _forbid_spawn(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"unexpected subprocess spawn during footprint probe: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_spawn)
    step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-example",
        phase="runtime_reconcile",
        payload=payload,
        runtime_root=root,
        target_version="1.2.3",
    )
    assert update_runtime_plan._runtime_footprint_current(step) is True

    # Missing completion marker must fail closed (False).
    (slot / ".install-complete.json").unlink()
    assert update_runtime_plan._runtime_footprint_current(step) is False


def test_runtime_footprint_current_rejects_ambient_sys_path_fallback_and_syntax_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import sys

    # Decoy helper on ambient sys.path must NEVER mask missing helpers in payload/scripts.
    decoy = tmp_path / "ambient-decoy"
    decoy.mkdir()
    (decoy / "versioned_runtime.py").write_text(
        "SLOT_PYTHON_SUBPATHS = ()\n"
        "def is_complete(*_a, **_kw): return True\n"
        "def slot_python(*_a, **_kw): return 'decoy'\n",
        encoding="utf-8",
    )
    (decoy / "versioned_runtime_readiness.py").write_text(
        "def deployment_runtime_version(*_a, **_kw): return '1.2.3'\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(decoy))

    root = tmp_path / "runtime"
    root.mkdir()
    (root / "deploy-manifest.json").write_text(
        json.dumps({"schema_version": 3, "runtime_version": "1.2.3", "source": {"version": "1.2.3"}}),
        encoding="utf-8",
    )
    (root / "current-version").write_text("1.2.3\n", encoding="utf-8")

    empty_payload = tmp_path / "missing-helpers"
    (empty_payload / "scripts").mkdir(parents=True)
    missing_step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-example",
        phase="runtime_reconcile",
        payload=empty_payload,
        runtime_root=root,
        target_version="1.2.3",
    )
    assert update_runtime_plan._runtime_footprint_current(missing_step) is False

    # Malformed payload helper (SyntaxError) must return False rather than aborting.
    bad_payload = tmp_path / "malformed-helpers"
    (bad_payload / "scripts").mkdir(parents=True)
    (bad_payload / "scripts" / "versioned_runtime.py").write_text("def broken(:\n", encoding="utf-8")
    (bad_payload / "scripts" / "versioned_runtime_readiness.py").write_text(
        "def deployment_runtime_version(*_a, **_kw): return '1.2.3'\n", encoding="utf-8",
    )
    bad_step = update_runtime_plan.RuntimeUpdateStep(
        name="agent-example",
        phase="runtime_reconcile",
        payload=bad_payload,
        runtime_root=root,
        target_version="1.2.3",
    )
    assert update_runtime_plan._runtime_footprint_current(bad_step) is False
    assert str(decoy) in sys.path


def test_preflight_inprocess_isolates_colliding_payloads_and_restores_state_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import sys
    from agent_worktrees import _preflight_inprocess

    # 1. Two distinct payloads with colliding helper module names must never cross-bleed.
    for tag in ("alpha", "beta"):
        sdir = tmp_path / tag / "scripts"
        sdir.mkdir(parents=True)
        (sdir / "resolve_effective_config.py").write_text(f"TAG = {tag!r}\n", encoding="utf-8")
        (sdir / "probe.py").write_text(
            "import resolve_effective_config\nprint(resolve_effective_config.TAG)\n",
            encoding="utf-8",
        )
    rc_a, out_a = _preflight_inprocess.run_preflight_script(
        tmp_path / "alpha" / "scripts" / "probe.py", [], cwd=tmp_path / "alpha", environment={},
    )
    rc_b, out_b = _preflight_inprocess.run_preflight_script(
        tmp_path / "beta" / "scripts" / "probe.py", [], cwd=tmp_path / "beta", environment={},
    )
    assert (rc_a, out_a.strip()) == (0, "alpha")
    assert (rc_b, out_b.strip()) == (0, "beta")
    assert "resolve_effective_config" not in sys.modules

    # 2. Mutating env, cwd, sys.path, sys.argv, stdout/stderr, and raising Exception or SystemExit
    #    must leave caller state 100% restored, and POSIX register_at_fork must not accumulate.
    fork_calls: list[object] = []
    monkeypatch.setattr(os, "register_at_fork", lambda **kw: fork_calls.append(kw), raising=False)

    other_dir = tmp_path / "mutated-cwd"
    other_dir.mkdir()
    orig_env = dict(os.environ)
    orig_cwd = os.getcwd()
    orig_path = list(sys.path)
    orig_argv = list(sys.argv)
    orig_stdout = sys.stdout
    orig_stderr = sys.stderr

    for mode, expected_rc in (("raise", 1), ("exit", 3)):
        script = tmp_path / f"fail_{mode}.py"
        body = (
            "import os, sys\n"
            "os.environ['LEAKED_PREFLIGHT_VAR'] = '1'\n"
            f"os.chdir({str(other_dir)!r})\n"
            "sys.path.insert(0, '/nonexistent-leaked-path')\n"
            "sys.argv = ['mutated']\n"
            "if hasattr(os, 'register_at_fork'): os.register_at_fork(after_in_child=lambda: None)\n"
            "print('noisy stdout')\n"
            "print('noisy stderr', file=sys.stderr)\n"
            + ("raise RuntimeError('boom')\n" if mode == "raise" else "raise SystemExit(3)\n")
        )
        script.write_text(body, encoding="utf-8")
        rc, out = _preflight_inprocess.run_preflight_script(
            script, ["--flag"], cwd=tmp_path, environment={"ONLY_CHILD": "yes"},
        )
        assert rc == expected_rc
        assert "noisy stdout" in out
        assert dict(os.environ) == orig_env
        assert os.getcwd() == orig_cwd
        assert list(sys.path) == orig_path
        assert list(sys.argv) == orig_argv
        assert sys.stdout is orig_stdout
        assert sys.stderr is orig_stderr
    assert fork_calls == []

    # 3. Newly imported stdlib modules remain cached (no repeated eviction/shutdown leaks),
    #    while non-regular metadata files and expired deadlines fail closed immediately.
    stdlib_name = "colorsys"
    monkeypatch.delitem(sys.modules, stdlib_name, raising=False)
    stdlib_script = tmp_path / "import_stdlib.py"
    stdlib_script.write_text(f"import {stdlib_name}\nprint('ok')\n", encoding="utf-8")
    rc1, _ = _preflight_inprocess.run_preflight_script(
        stdlib_script, [], cwd=tmp_path, environment={},
    )
    first_mod = sys.modules.get(stdlib_name)
    rc2, _ = _preflight_inprocess.run_preflight_script(
        stdlib_script, [], cwd=tmp_path, environment={},
    )
    assert (rc1, rc2) == (0, 0)
    assert first_mod is not None and sys.modules.get(stdlib_name) is first_mod

    # Non-regular deploy-manifest.json (e.g. directory/FIFO) and deadline_s<=0 fail closed.
    bad_root = tmp_path / "nonregular-runtime"
    (bad_root / "deploy-manifest.json").mkdir(parents=True)
    ok_scripts = tmp_path / "ok-scripts"
    ok_scripts.mkdir()
    (ok_scripts / "versioned_runtime.py").write_text("", encoding="utf-8")
    (ok_scripts / "versioned_runtime_readiness.py").write_text("", encoding="utf-8")
    assert _preflight_inprocess.runtime_footprint_current(
        scripts_dir=ok_scripts,
        payload=tmp_path,
        root=bad_root,
        package="1.0.0",
        plugin="agent-example",
        prepared=False,
        promoted_commit="",
        environment={},
    ) is False
    assert _preflight_inprocess.runtime_footprint_current(
        scripts_dir=ok_scripts,
        payload=tmp_path,
        root=bad_root,
        package="1.0.0",
        plugin="agent-example",
        prepared=False,
        promoted_commit="",
        environment={},
        deadline_s=0.0,
    ) is False


def test_preflight_inprocess_enforces_positive_deadlines_during_reader_hashing_and_completion(
    tmp_path: Path,
) -> None:
    import json
    import time
    from agent_worktrees import _preflight_inprocess

    # 1. Slow activation reader exceeding timeout_s fails closed promptly without stalling.
    slow_script = tmp_path / "slow_reader.py"
    slow_script.write_text("import time\ntime.sleep(10.0)\nprint('host')\n", encoding="utf-8")
    started = time.monotonic()
    rc, out = _preflight_inprocess.run_preflight_script(
        slow_script, [], cwd=tmp_path, environment={}, timeout_s=0.05,
    )
    elapsed = time.monotonic() - started
    assert rc == 1 and out == ""
    assert elapsed < 2.0

    # 2. Positive deadline expiring mid-assembly_hash stops further file work via on_progress.
    hash_scripts = tmp_path / "hash-scripts"
    hash_scripts.mkdir()
    hash_log = tmp_path / "hash-steps.log"
    (hash_scripts / "versioned_runtime.py").write_text(
        "SLOT_PYTHON_SUBPATHS = ()\n"
        "def is_complete(*_a, **_kw): return True\n"
        "def slot_python(*_a, **_kw): return 'ok'\n",
        encoding="utf-8",
    )
    (hash_scripts / "versioned_runtime_readiness.py").write_text(
        "def deployment_runtime_version(*_a, **_kw): return '1.0.0'\n", encoding="utf-8",
    )
    (hash_scripts / "versioned_runtime_source.py").write_text(
        "import time\n"
        "def assembly_hash(_payload, *, on_progress=None):\n"
        f"    log = open({str(hash_log)!r}, 'a', encoding='utf-8')\n"
        "    try:\n"
        "        for i in range(10):\n"
        "            log.write(f'{i}\\n'); log.flush()\n"
        "            time.sleep(0.15)\n"
        "            if on_progress is not None:\n"
        "                on_progress()\n"
        "    finally:\n"
        "        log.close()\n"
        "    return 'a' * 64\n"
        "def runtime_version(pkg, commit, digest): return f'{pkg}+source.{commit}.{digest[:16]}'\n",
        encoding="utf-8",
    )
    hash_root = tmp_path / "hash-root"
    hash_root.mkdir()
    (hash_root / "deploy-manifest.json").write_text(
        json.dumps({
            "runtime_version": "1.0.0+source." + "a" * 40 + "." + "a" * 16,
            "runtime_source": {
                "plugin": "agent-example",
                "package_version": "1.0.0",
                "source_commit": "a" * 40,
                "assembly_hash": "a" * 64,
                "runtime_version": "1.0.0+source." + "a" * 40 + "." + "a" * 16,
            },
        }),
        encoding="utf-8",
    )
    (hash_root / "current-version").write_text(
        "1.0.0+source." + "a" * 40 + "." + "a" * 16 + "\n", encoding="utf-8",
    )
    assert _preflight_inprocess.runtime_footprint_current(
        scripts_dir=hash_scripts,
        payload=tmp_path,
        root=hash_root,
        package="1.0.0",
        plugin="agent-example",
        prepared=False,
        promoted_commit="a" * 40,
        environment={},
        deadline_s=0.45,
    ) is False
    steps_run = hash_log.read_text(encoding="utf-8").splitlines()
    assert 1 <= len(steps_run) < 10

    # 3. Positive deadline expiring during is_complete() must NOT return True.
    slow_comp_scripts = tmp_path / "slow-complete-scripts"
    slow_comp_scripts.mkdir()
    (slow_comp_scripts / "versioned_runtime.py").write_text(
        "import time\n"
        "SLOT_PYTHON_SUBPATHS = ()\n"
        "def is_complete(*_a, **_kw):\n"
        "    time.sleep(0.45)\n"
        "    return True\n"
        "def slot_python(*_a, **_kw): return 'ok'\n",
        encoding="utf-8",
    )
    (slow_comp_scripts / "versioned_runtime_readiness.py").write_text(
        "def deployment_runtime_version(*_a, **_kw): return '1.0.0'\n", encoding="utf-8",
    )
    comp_root = tmp_path / "comp-root"
    comp_root.mkdir()
    (comp_root / "deploy-manifest.json").write_text(
        json.dumps({"runtime_version": "1.0.0"}), encoding="utf-8",
    )
    (comp_root / "current-version").write_text("1.0.0\n", encoding="utf-8")
    assert _preflight_inprocess.runtime_footprint_current(
        scripts_dir=slow_comp_scripts,
        payload=tmp_path,
        root=comp_root,
        package="1.0.0",
        plugin="agent-example",
        prepared=False,
        promoted_commit="",
        environment={},
        deadline_s=0.30,
    ) is False

    # 4. Blocking FIFO opened by an activation reader fails closed immediately (no hang).
    import os
    import stat

    fifo_path = tmp_path / "blocked.fifo"
    reader_script = tmp_path / "read_fifo.py"
    reader_script.write_text(
        f"from pathlib import Path\nprint(Path({str(fifo_path)!r}).read_text(encoding='utf-8'))\n",
        encoding="utf-8",
    )
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo_path)
        t0 = time.monotonic()
        rc_fifo, out_fifo = _preflight_inprocess.run_preflight_script(
            reader_script, [], cwd=tmp_path, environment={}, timeout_s=0.2,
        )
        assert rc_fifo == 1 and out_fifo == ""
        assert (time.monotonic() - t0) < 0.15
    else:
        fifo_path.write_text("placeholder", encoding="utf-8")
        orig_stat = os.stat
        fake_fifo = os.stat_result((stat.S_IFIFO | 0o600, 0, 0, 1, 0, 0, 0, 0, 0, 0))

        def _fake_stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            if os.path.normcase(os.path.abspath(os.fsdecode(path))) == os.path.normcase(
                os.path.abspath(str(fifo_path))
            ):
                return fake_fifo
            return orig_stat(path, *args, **kwargs)

        orig_os_stat = os.stat
        setattr(os, "stat", _fake_stat)
        try:
            rc_fifo, out_fifo = _preflight_inprocess.run_preflight_script(
                reader_script, [], cwd=tmp_path, environment={}, timeout_s=0.2,
            )
        finally:
            setattr(os, "stat", orig_os_stat)
        assert rc_fifo == 1 and out_fifo == ""

    # 5. Non-sleep Future.result() wait and CPU-only infinite loop both abort cleanly at timeout_s.
    future_script = tmp_path / "wait_future.py"
    future_script.write_text(
        "from concurrent.futures import Future\nFuture().result()\nprint('unreachable')\n",
        encoding="utf-8",
    )
    t_fut = time.monotonic()
    rc_fut, out_fut = _preflight_inprocess.run_preflight_script(
        future_script, [], cwd=tmp_path, environment={}, timeout_s=0.05,
    )
    assert rc_fut == 1 and out_fut == ""
    assert (time.monotonic() - t_fut) < 1.0

    cpu_script = tmp_path / "spin_cpu.py"
    cpu_script.write_text(
        "x = 0\nwhile True:\n    x += 1\n",
        encoding="utf-8",
    )
    t_cpu = time.monotonic()
    rc_cpu, out_cpu = _preflight_inprocess.run_preflight_script(
        cpu_script, [], cwd=tmp_path, environment={}, timeout_s=0.05,
    )
    assert rc_cpu == 1 and out_cpu == ""
    assert (time.monotonic() - t_cpu) < 1.0

    # 6. Real versioned_runtime_source.assembly_hash on a multi-file payload uses the inline
    #    executor on vrs._runtime()'s fingerprint component and starts 0 worker threads.
    import shutil
    import threading

    real_payload = tmp_path / "real-source-payload"
    real_scripts = real_payload / "scripts"
    real_scripts.mkdir(parents=True)
    src_vr = Path(__file__).resolve().parents[3] / "libs" / "versioned-runtime"
    for helper in src_vr.glob("versioned_runtime*.py"):
        shutil.copyfile(helper, real_scripts / helper.name)
    for idx in range(12):
        (real_payload / f"mod_{idx}.py").write_text(f"X = {idx}\n", encoding="utf-8")
    (real_payload / "pyproject.toml").write_text(
        '[project]\nname = "agent-example"\nversion = "1.0.0"\n', encoding="utf-8",
    )
    real_root = tmp_path / "real-source-root"
    real_root.mkdir()
    (real_root / "deploy-manifest.json").write_text(
        json.dumps({
            "runtime_version": "1.0.0+source." + "a" * 40 + ".0000000000000000",
            "runtime_source": {
                "plugin": "agent-example",
                "package_version": "1.0.0",
                "source_commit": "a" * 40,
                "assembly_hash": "0" * 64,
                "runtime_version": "1.0.0+source." + "a" * 40 + ".0000000000000000",
            },
        }),
        encoding="utf-8",
    )
    (real_root / "current-version").write_text(
        "1.0.0+source." + "a" * 40 + ".0000000000000000\n", encoding="utf-8",
    )
    started_threads: list[object] = []
    orig_thread_start = threading.Thread.start

    def _forbid_thread_start(self: threading.Thread) -> None:
        started_threads.append(self)
        orig_thread_start(self)

    setattr(threading.Thread, "start", _forbid_thread_start)
    try:
        # Digest mismatch returns False after hashing all 12+ files inline with 0 threads.
        assert _preflight_inprocess.runtime_footprint_current(
            scripts_dir=real_scripts,
            payload=real_payload,
            root=real_root,
            package="1.0.0",
            plugin="agent-example",
            prepared=False,
            promoted_commit="a" * 40,
            environment={},
            deadline_s=15.0,
        ) is False
    finally:
        setattr(threading.Thread, "start", orig_thread_start)
    assert started_threads == []

    # 7. CPU-only infinite loop inside footprint is_complete() aborts promptly at deadline_s.
    cpu_fp_scripts = tmp_path / "cpu-fp-scripts"
    cpu_fp_scripts.mkdir()
    (cpu_fp_scripts / "versioned_runtime.py").write_text(
        "SLOT_PYTHON_SUBPATHS = ()\n"
        "def is_complete(*_a, **_kw):\n"
        "    n = 0\n"
        "    while True:\n"
        "        n += 1\n"
        "def slot_python(*_a, **_kw): return 'ok'\n",
        encoding="utf-8",
    )
    (cpu_fp_scripts / "versioned_runtime_readiness.py").write_text(
        "def deployment_runtime_version(*_a, **_kw): return '1.0.0'\n", encoding="utf-8",
    )
    t_fp = time.monotonic()
    assert _preflight_inprocess.runtime_footprint_current(
        scripts_dir=cpu_fp_scripts,
        payload=tmp_path,
        root=comp_root,
        package="1.0.0",
        plugin="agent-example",
        prepared=False,
        promoted_commit="",
        environment={},
        deadline_s=0.1,
    ) is False
    assert (time.monotonic() - t_fp) < 1.5
