"""Unit tests for tools/select_python_native_lanes.py."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
import yaml

import select_python_native_lanes as lanes

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "python-selection-native.yml"
DARWIN_TEST = "libs/agent-procutil/tests/test_darwin_caller_owned.py"


def admits(condition: str, selection: dict[str, bool]) -> bool:
    flags = []
    for arm in condition.split("||"):
        match = re.fullmatch(r"needs\.changes\.outputs\.(\w+) == 'true'", " ".join(arm.split()))
        assert match is not None, arm
        flags.append(match[1])
    return any(selection[flag] for flag in flags)


def test_darwin_test_only_admits_its_macos_job_and_both_proof_steps() -> None:
    jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
    selection = lanes.classify_paths([DARWIN_TEST, ".changefiles/test.json"])
    assert jobs["changes"]["outputs"]["darwin_caller_owned"] == "${{ steps.select.outputs.darwin_caller_owned }}"
    assert [name for name, job in jobs.items() if name != "changes" and admits(job["if"], selection)] == [
        "macos-admission-a",
    ]
    steps = jobs["macos-admission-a"]["steps"]
    proof_names = {
        "Qualify native macOS support admission and owned-group cleanup",
        "Require actual macOS support, bounded execution and caller-death controls",
    }
    proof = [step["if"] for step in steps if step.get("name") in proof_names]
    assert len(proof) == 2
    for paths in (
        [DARWIN_TEST], ["plugins/agent-mcp/scripts/install.sh"],
        ["libs/agent-procutil/src/agent_procutil/_darwin_caller_owned.py"], [],
    ):
        scoped = lanes.classify_paths(paths)
        assert all(admits(condition, scoped) for condition in proof)
        if not paths or paths[0].endswith("/_darwin_caller_owned.py"):
            assert scoped["all"] and all(
                admits(job["if"], scoped) for name, job in jobs.items() if name != "changes"
            )


def test_rename_into_darwin_test_keeps_old_subsystem(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.check_output(
            ["git", *args], cwd=tmp_path, encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=15,
        ).strip()

    git("init", "-q")
    old = "plugins/agent-mcp/tests/test_previous.py"
    (tmp_path / old).parent.mkdir(parents=True)
    (tmp_path / old).write_text("def test_old():\n    pass\n", encoding="utf-8")
    git("add", ".")
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / DARWIN_TEST).parent.mkdir(parents=True)
    git("mv", old, DARWIN_TEST)
    git("-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "rename")
    selected = lanes.classify_paths(lanes.changed_files_from_git("pull_request", base, "HEAD", tmp_path) or [])
    assert not selected["all"] and selected["mcp"] and selected["darwin_caller_owned"]


@pytest.mark.parametrize(("filename", "job_name", "evidence_step"), [
    ("test_daemon_instances_linux.py", "linux-admission-core", "Require actual Linux cleanup control"),
    (
        "test_daemon_python_selection.py",
        "windows-mixed-python",
        "Require all six actual-interpreter controls without prerequisite skips",
    ),
])
def test_daemon_test_edits_admit_command_bootstrap_and_keep_native_evidence(
    filename: str, job_name: str, evidence_step: str,
) -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    path = f"libs/agent-procutil/tests/{filename}"
    assert path in workflow.get("on", workflow.get(True))["pull_request"]["paths"]
    selection = lanes.classify_paths([path, "docs/pipelines.md"])
    jobs = workflow["jobs"]
    assert {name for name, job in jobs.items() if name != "changes" and admits(job["if"], selection)} == {
        "linux-admission-core", "windows-core", "windows-command-runtime", "windows-mixed-python",
    }
    steps = jobs[job_name]["steps"]
    assert admits(next(step["if"] for step in steps if filename in step.get("run", "")), selection)
    assert admits(next(step["if"] for step in steps if step.get("name") == evidence_step), selection)

    shared = lanes.classify_paths([path, "libs/agent-procutil/src/agent_procutil/daemon_instances.sh"])
    assert all(shared.values())


@pytest.mark.parametrize("event", ["workflow_dispatch", "pull_request"])
def test_unavailable_diff_retains_full_native_selection(event: str, tmp_path: Path) -> None:
    selected = lanes.classify_paths(lanes.changed_files_from_git(event, "unavailable", "HEAD", tmp_path) or [])
    assert all(selected.values())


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
        ["tools/typecheck-projects.json", ".github/workflows/ci.yml", "docs/pipelines.md"],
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
