"""Unit tests for tools/select_python_native_lanes.py."""

from __future__ import annotations

from pathlib import Path

import yaml

import select_python_native_lanes as lanes

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "python-selection-native.yml"


def test_single_plugin_change_selects_only_its_subsystem() -> None:
    result = lanes.classify_paths(["plugins/agent-ssh/scripts/install.sh"])
    assert result["all"] is False
    assert result["ssh"] is True
    assert all(
        result[name] is False for name in lanes.SUBSYSTEMS if name != "ssh"
    )


def test_payload_plugin_test_selects_only_its_subsystem() -> None:
    result = lanes.classify_paths(
        ["libs/payload-invocation/tests/test_machines_ready_source.py"]
    )
    assert result["all"] is False
    assert result["machines"] is True
    assert sum(1 for name in lanes.SUBSYSTEMS if result[name]) == 1


def test_dispatch_change_also_selects_command_bootstrap() -> None:
    result = lanes.classify_paths(["plugins/agent-dispatch/scripts/install.ps1"])
    assert result["all"] is False
    assert result["dispatch"] is True
    assert result["command_bootstrap"] is True
    assert result["ssh"] is False


def test_vault_change_also_selects_command_bootstrap() -> None:
    for path in (
        "plugins/agent-vault/scripts/install.sh",
        "libs/payload-invocation/tests/test_vault_ready_source.py",
    ):
        result = lanes.classify_paths([path])
        assert result["all"] is False
        assert result["vault"] is True
        assert result["command_bootstrap"] is True
        assert result["ssh"] is False


def test_ssh_installer_registry_test_selects_both_ssh_and_bridge() -> None:
    result = lanes.classify_paths(["libs/payload-invocation/tests/test_ssh_installer_registry.py"])
    assert result["all"] is False
    assert result["ssh"] is True
    assert result["bridge"] is True
    assert result["vault"] is False


def test_shared_or_unknown_path_fails_closed_to_all() -> None:
    for path in (
        "libs/installer-engine/bootstrap-uv.ps1",
        "libs/agent-procutil/src/agent_procutil/daemon_instances.ps1",
        "libs/payload-invocation/generate.py",
        ".github/workflows/python-selection-native.yml",
        "tools/installer_engine_ref.py",
        "README.md",
    ):
        result = lanes.classify_paths([path])
        assert result["all"] is True
        assert all(result[name] is True for name in lanes.SUBSYSTEMS)


def test_plugin_change_with_changefile_stays_scoped() -> None:
    result = lanes.classify_paths([
        "plugins/agent-ssh/scripts/install.sh",
        ".changefiles/20261206-ssh-fix.json",
    ])
    assert result["all"] is False
    assert result["ssh"] is True
    assert all(result[name] is False for name in lanes.SUBSYSTEMS if name != "ssh")


def test_plugin_change_with_inert_metadata_docs_or_other_workflow_stays_scoped() -> None:
    vault = lanes.classify_paths([
        "plugins/agent-vault/scripts/install.sh",
        ".changefiles/20261206-vault-fix.json",
        ".github/workflows/vault-generation-management.yml",
        "tools/promotion-unit-manifest.json",
        "tools/typecheck-projects.json",
        "docs/pipelines.md",
    ])
    assert vault["all"] is False
    assert vault["vault"] is True
    assert vault["command_bootstrap"] is True
    assert all(
        vault[name] is False
        for name in lanes.SUBSYSTEMS
        if name not in ("vault", "command_bootstrap")
    )

    dispatch = lanes.classify_paths([
        "plugins/agent-dispatch/scripts/install.ps1",
        "tools/module-size-baseline.json",
        "tools/promotion-unit-manifest.json",
        "efforts/active/sample/README.md",
        "visions/sample/README.md",
    ])
    assert dispatch["all"] is False
    assert dispatch["dispatch"] is True
    assert dispatch["command_bootstrap"] is True
    assert all(
        dispatch[name] is False
        for name in lanes.SUBSYSTEMS
        if name not in ("dispatch", "command_bootstrap")
    )


def test_github_actions_and_own_workflow_still_fail_closed() -> None:
    for path in (
        ".github/workflows/python-selection-native.yml",
        ".github/actions/pin-uv-python/action.yml",
        "tools/select_python_native_lanes.py",
    ):
        result = lanes.classify_paths([
            "plugins/agent-vault/scripts/install.sh",
            path,
        ])
        assert result["all"] is True, path
        assert all(result[name] is True for name in lanes.SUBSYSTEMS), path


def test_shared_cross_lane_test_files_fail_closed_to_all() -> None:
    for path in (
        "libs/payload-invocation/tests/test_bridge_service_source.py",
        "libs/payload-invocation/tests/test_budget_index_source.py",
        "libs/payload-invocation/tests/test_codespaces_installer_bootstrap.py",
        "libs/payload-invocation/tests/test_logger_installer_bootstrap.py",
        "libs/payload-invocation/tests/test_vault_windows_service_source.py",
    ):
        result = lanes.classify_paths([path])
        assert result["all"] is True, path
        assert all(result[name] is True for name in lanes.SUBSYSTEMS), path


def test_empty_diff_fails_closed_to_all() -> None:
    for paths in (
        [],
        [".changefiles/20261206-only.json"],
        ["tools/promotion-unit-manifest.json", ".github/workflows/ci.yml", "docs/pipelines.md"],
    ):
        result = lanes.classify_paths(paths)
        assert result["all"] is True
        assert all(result[name] is True for name in lanes.SUBSYSTEMS)


def test_every_workflow_trigger_path_selects_at_least_one_subsystem() -> None:
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = raw.get("on", raw.get(True))
    paths = on["pull_request"]["paths"]
    assert paths
    for trigger_path in paths:
        sample = trigger_path.replace("*.py", "sample.py").replace("**", "sample.py")
        result = lanes.classify_paths([sample])
        assert result["all"] or any(result[name] for name in lanes.SUBSYSTEMS), trigger_path


def test_workflow_steps_have_valid_job_env_no_github_job_and_unique_junit_dirs() -> None:
    import re

    text = WORKFLOW.read_text(encoding="utf-8")
    assert "github.job" not in text
    raw = yaml.safe_load(text)
    for jname, jdef in raw["jobs"].items():
        if jname == "changes":
            continue
        job_env = set((jdef.get("env") or {}).keys())
        seen_junit_dirs: set[str] = set()
        for st in jdef["steps"]:
            senv = st.get("env") or {}
            for val in senv.values():
                for ref in re.findall(r"\$\{\{\s*env\.([A-Za-z0-9_]+)\s*\}\}", str(val)):
                    assert ref in job_env, f"{jname}: step {st.get('name')!r} references env.{ref} missing from job env"
            run = str(st.get("run", ""))
            for jdir in re.findall(r"--junit-dir\s+([^\s\"'`]+)", run):
                assert jdir not in seen_junit_dirs, f"{jname}: duplicate --junit-dir {jdir}"
                seen_junit_dirs.add(jdir)
