"""Prepared-only MCP ingress retains the finite native removal owner."""
from __future__ import annotations

from collections.abc import Callable
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
import venv

import pytest

from test_codespaces_installer_bootstrap import (
    ROOT, Seed, prepared_uninstall_python as prepared_uninstall_python,
    seed as seed, support,
)

pytestmark = [
    pytest.mark.portfolio_tier("T2"), pytest.mark.effect("process"),
    pytest.mark.effect("filesystem"),
    pytest.mark.skipif(sys.platform == "darwin", reason="Finite MCP removal supports Windows and Linux"),
]

_spec = importlib.util.spec_from_file_location(
    "_mcp_removal_fixture", ROOT / "plugins/agent-mcp/tests/test_legacy_runtime_uninstall.py",
)
assert _spec is not None and _spec.loader is not None
legacy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(legacy)


@pytest.mark.parametrize("shell", support.HOSTS)
@pytest.mark.parametrize("materialized", (False, True), ids=("raw", "materialized"))
@pytest.mark.parametrize("seed", ("agent-mcp",), indirect=True)
@pytest.mark.parametrize(
    "mode", ("remove", "missing-uv", "missing-request", "unprepared",
             "internal-bootstrap", "foreign", "active"),
)
def test_mcp_prepared_removal(
    seed: Seed, shell: str, materialized: bool, mode: str, tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    # The generic seed changes its synthetic module; this caller retains MCP's real owner.
    shutil.copy2(
        ROOT / "plugins/agent-mcp/scripts/uninstall-profile.json",
        seed.scripts / "uninstall-profile.json",
    )
    helper = seed.scripts / "uninstall_runtime.py"
    text = helper.read_text()
    census = '    needle = str(root).replace("\\\\", "/").casefold()\n'
    assert text.count(census) == 1
    # Scope only the census adapter; retain native observation and refusal/deletion policy.
    helper.write_text(text.replace(census, census + (
        '    rows = [row for row in rows if row["pid"] == os.getpid() or\n'
        '            needle + "/" in (row["image"] + " " + row["command"]).replace("\\\\", "/").casefold()]\n'
    )), encoding="utf-8")
    root, _, durable = legacy._fixture(tmp_path / "legacy")
    env = {**seed.env, "HOME": str(root.parent), "USERPROFILE": str(root.parent)}
    if mode == "missing-uv":
        seed.uv.rename(seed.uv.with_name("unavailable-" + seed.uv.name))
    elif mode == "missing-request":
        (seed.support / "installer-instance-python-version.txt").unlink()
    elif mode == "unprepared":
        store = tmp_path / "empty-store"
        store.mkdir()
        env["UV_PYTHON_INSTALL_DIR"] = str(store)
    elif mode == "internal-bootstrap":
        env["UV_PYTHON_INSTALL_DIR"] = str(support._internal_store(
            root, seed.python, Path(env["UV_PYTHON_INSTALL_DIR"]),
        ))
    elif mode == "foreign":
        (root / "deploy-manifest.json").write_text(
            '{"schema_version":3,"service":"another-product"}', encoding="utf-8",
        )
    process: subprocess.Popen[str] | None = None
    if mode == "active":
        slot = root / "versions/1.0.0"
        venv.EnvBuilder(with_pip=False).create(slot)
        process = subprocess.Popen(
            [str(support._python(slot)), "-I", "-B", "-c",
             "import sys; print('ready',flush=True); sys.stdin.readline()"],
            env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, creationflags=support.FLAGS,
        )
        assert process.stdout is not None and process.stdout.readline().strip() == "ready"
    command = (
        [support._host(shell), str(seed.scripts / "init.sh"), "uninstall", "--install-dir", str(root)]
        if shell == "bash" else
        [support._host(shell), "-NoProfile", "-NonInteractive", "-File",
         str(seed.scripts / "init.ps1"), "-Action", "uninstall", "-InstallDir", str(root)]
    )
    before = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    lock_identity = (root / ".install.lock").stat().st_ino
    samples = []
    try:
        for _ in range(2 if mode == "remove" else 1):
            started = time.monotonic()
            result = subprocess.run(
                command, capture_output=True, text=True, env=env, cwd=root.parent,
                timeout=60, creationflags=support.FLAGS,
            )
            samples.append(time.monotonic() - started)
            assert (result.returncode == 0) == (mode == "remove"), result.stdout + result.stderr
            assert not Path(env["AMBIENT_MARKER"]).exists()
            if mode == "remove":
                legacy._assert_derived(root, present=False)
                assert (root / ".install.lock").stat().st_ino == lock_identity
                for name, content in durable.items():
                    if name != ".install.lock":
                        assert (root / name).read_bytes() == content
                local_bin = root.parent / ".local/bin"
                assert not (local_bin / "agent-mcp").exists()
                assert not (local_bin / "agent-mcp.cmd").exists()
                assert (local_bin / "agent-mcp.ps1").read_text() == "operator command"
            else:
                # The finite owner may stamp its existing lock only after admission.
                after = {str(p): p.read_bytes() for p in root.rglob("*") if p.is_file()}
                lock = str(root / ".install.lock")
                if mode == "active":
                    assert process is not None and process.poll() is None
                    assert "Active" in result.stderr, result.stdout + result.stderr
                    before.pop(lock, None)
                    after.pop(lock, None)
                    for added in after.keys() - before.keys():
                        relative = Path(added).relative_to(root)
                        assert relative.parent.as_posix() in (
                            ".construction-leases", ".publication-leases", ".retention-leases",
                            "snapshots/.construction-leases",
                        ) and relative.suffix == ".lock" and after[added] == b""
                        del after[added]
                assert after == before
                legacy._assert_derived(root, present=True)
    finally:
        if process is not None:
            process.communicate("\n", timeout=15)
            assert process.returncode == 0
    calls = seed.log.read_text().splitlines() if seed.log.exists() else []
    assert not any(any(action in call for action in ("python install", " pip ", " run ")) for call in calls)
    if mode not in ("missing-uv", "missing-request"):
        assert sum("python find" in call for call in calls) == len(samples), calls
    record_property("mcp_prepared_removal", json.dumps({
        "shell": shell, "materialized": materialized, "mode": mode,
        "network": "disabled", "bootstrap_python": "3.11.18", "ambient_calls": 0,
        "process_inventory": "fixture-root-and-inspector",
        "uv_calls": calls, "samples_seconds": samples,
    }, sort_keys=True))
