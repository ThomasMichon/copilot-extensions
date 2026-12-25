"""Tests for validated subdirectory targeting in ``agent-containers exec``."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_containers import copilot_process_auth as process_auth
from agent_containers import exec_subdir


def test_normalize_exec_subdir_valid_and_empty() -> None:
    assert exec_subdir.normalize_exec_subdir(None) is None
    assert exec_subdir.normalize_exec_subdir("") is None
    assert exec_subdir.normalize_exec_subdir("   ") is None
    assert exec_subdir.normalize_exec_subdir("apps/demo/") == "apps/demo"
    assert exec_subdir.normalize_exec_subdir(r"apps\demo") == "apps/demo"


@pytest.mark.parametrize(
    "bad",
    [
        "/abs/path",
        r"\rooted",
        "C:/windows/path",
        "../escape",
        "apps/../escape",
        "apps/./sub",
        "bad\nline",
        "bad\x00null",
    ],
)
def test_normalize_exec_subdir_rejects_unsafe(bad: str) -> None:
    with pytest.raises(ValueError):
        exec_subdir.normalize_exec_subdir(bad)


def test_resolve_exec_subdir_reads_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(exec_subdir.AGENT_CONTAINERS_EXEC_SUBDIR_ENV, raising=False)
    assert exec_subdir.resolve_exec_subdir() is None
    monkeypatch.setenv(exec_subdir.AGENT_CONTAINERS_EXEC_SUBDIR_ENV, "packages/app-a/")
    assert exec_subdir.resolve_exec_subdir() == "packages/app-a"


def test_retarget_exec_subdir_replaces_embedded_cd_and_adds_symlink_guard() -> None:
    base_cmd = "cd /workspaces/repo && copilot --acp"
    out = exec_subdir.retarget_exec_subdir(base_cmd, "/workspaces/repo", "packages/app-a")
    assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in out
    assert "_ab_sub=$(cd -P -- /workspaces/repo/packages/app-a && pwd -P)" in out
    assert "cd -- /workspaces/repo/packages/app-a && copilot --acp" in out
    assert "cd /workspaces/repo &&" not in out


def test_retarget_exec_subdir_composes_after_process_auth_wrap_command() -> None:
    wrapped = process_auth.wrap_command(
        "cd /workspaces/repo && copilot --acp",
        "/run/user/1000/auth.env",
    )
    out = exec_subdir.retarget_exec_subdir(wrapped, "/workspaces/repo", "packages/app-a")
    assert out.startswith("unset ")
    assert "export PATH=" in out
    assert "cd -- /workspaces/repo/packages/app-a && copilot --acp" in out
    assert "cd /workspaces/repo &&" not in out


def test_retarget_exec_subdir_prepends_when_command_has_no_cd() -> None:
    out = exec_subdir.retarget_exec_subdir("copilot --acp", "/workspaces/repo", "packages/app-a")
    assert out.endswith("cd -- /workspaces/repo/packages/app-a && copilot --acp")


def test_retarget_exec_subdir_rejects_relative_workspace() -> None:
    with pytest.raises(ValueError, match="absolute POSIX workspace_folder"):
        exec_subdir.retarget_exec_subdir("copilot --acp", "relative/ws", "packages/app-a")


def test_retarget_exec_subdir_ignores_cd_inside_quoted_arguments() -> None:
    plugin_arg = "'/cache/plugin; cd /tmp && addon'"
    base_cmd = f"cd /workspaces/repo && copilot --acp --plugin-dir {plugin_arg}"
    out = exec_subdir.retarget_exec_subdir(base_cmd, "/workspaces/repo", "packages/app-a")
    assert out.endswith(
        f"cd -- /workspaces/repo/packages/app-a && copilot --acp --plugin-dir {plugin_arg}"
    )
    assert "cd /workspaces/repo &&" not in out
    assert f"--plugin-dir {plugin_arg}" in out

    # Also verify double-quoted argument with no top-level cd prepends without mutating args.
    dq_cmd = 'copilot --acp --plugin-dir "/cache/plugin; cd /tmp && addon"'
    dq_out = exec_subdir.retarget_exec_subdir(dq_cmd, "/workspaces/repo", "packages/app-a")
    assert dq_out.endswith(f"cd -- /workspaces/repo/packages/app-a && {dq_cmd}")


@pytest.mark.parametrize(
    "compound_cmd",
    [
        "cd /workspaces/repo && copilot --acp || exit $?",
        "(cd /workspaces/repo && copilot --acp)",
        "cd /workspaces/repo && (cd /tmp && echo prep) && copilot --acp",
        "cd /workspaces/repo && { cd /tmp && echo ok; } && copilot --acp",
        "cd /workspaces/repo && copilot --acp | cat",
        "cd /workspaces/repo && echo hi && copilot --acp",
    ],
)
def test_retarget_exec_subdir_rejects_unsupported_compound_forms(compound_cmd: str) -> None:
    with pytest.raises(ValueError, match=r"compound|brace-group"):
        exec_subdir.retarget_exec_subdir(compound_cmd, "/workspaces/repo", "packages/app-a")


def test_retarget_exec_subdir_preserves_command_substitution_in_simple_command() -> None:
    subst_cmd = "cd /workspaces/repo && copilot --acp --arg $(cd /tmp && pwd)"
    out_subst = exec_subdir.retarget_exec_subdir(subst_cmd, "/workspaces/repo", "packages/app-a")
    assert out_subst.endswith(
        "cd -- /workspaces/repo/packages/app-a && copilot --acp --arg $(cd /tmp && pwd)"
    )
    assert "cd /workspaces/repo &&" not in out_subst

    quoted_in_subst = 'cd /workspaces/repo && copilot --acp --log-dir $(dirname "$HOME/log")'
    out_q = exec_subdir.retarget_exec_subdir(quoted_in_subst, "/workspaces/repo", "packages/app-a")
    assert out_q.endswith(
        'cd -- /workspaces/repo/packages/app-a && copilot --acp --log-dir $(dirname "$HOME/log")'
    )

    nested_dq = 'copilot --acp --log-dir "$(dirname "$HOME/log")"'
    out_ndq = exec_subdir.retarget_exec_subdir(nested_dq, "/workspaces/repo", "packages/app-a")
    assert out_ndq.endswith(f"cd -- /workspaces/repo/packages/app-a && {nested_dq}")


def test_retarget_exec_subdir_executes_in_target_subdir_posix(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import sys

    if sys.platform == "win32" or not shutil.which("sh"):
        pytest.skip("POSIX /bin/sh execution check")
    root = tmp_path / "ws"
    sub = root / "packages" / "app-a"
    sub.mkdir(parents=True)
    cmd = exec_subdir.retarget_exec_subdir(
        f"cd {root} && pwd -P",
        str(root),
        "packages/app-a",
    )
    proc = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True)
    assert Path(proc.stdout.strip()).resolve() == sub.resolve()


def test_require_exec_hosting_admits_effective_subdir_and_denies_nested_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from types import SimpleNamespace

    from agent_containers import hosting_policy

    monkeypatch.setenv(exec_subdir.AGENT_CONTAINERS_EXEC_SUBDIR_ENV, "nested-denied")
    monkeypatch.delenv("AGENT_CONTAINERS_EXEC_REPOSITORY_POLICY_CONTEXT", raising=False)

    executed: list[str] = []

    def _fake_run(_target: object, command: str, **_kwargs: object) -> SimpleNamespace:
        executed.append(command)
        denied = {
            "version": 1,
            "allowed": False,
            "repository": "/workspaces/repo/nested-denied",
            "expose_agent": False,
            "sources": ["/workspaces/repo/nested-denied/.agent-worktrees/config.yaml"],
            "denied_by": ["expose_agent"],
        }
        return SimpleNamespace(stdout=json.dumps(denied), stderr="", returncode=0)

    monkeypatch.setattr(hosting_policy, "_run", _fake_run)
    monkeypatch.setattr("agent_containers.config._installation_owner", lambda: None)

    target = SimpleNamespace(
        container_id="cid-1",
        user="dev",
        workspace_folder="/workspaces/repo",
        fleet=SimpleNamespace(driver=None),
        actual_profile="trusted",
    )
    with pytest.raises(RuntimeError, match="invalid policy"):
        hosting_policy.require_exec_hosting(target)  # type: ignore[arg-type]

    # Single container-exec round trip runs containment guard AND policy check at effective subdir.
    assert len(executed) == 1
    assert "_ab_root=" in executed[0]
    assert "agent-policy check" in executed[0]
    assert "/workspaces/repo/nested-denied" in executed[0]

    # Non-portable launch wrapper must also check policy at the effective subdir, not the root.
    wrapped = hosting_policy.exec_launch(
        "copilot --acp", "/workspaces/repo", portable=False, subdir="nested-denied",
    )
    assert "_ab_root=$(cd -P -- /workspaces/repo && pwd -P)" in wrapped
    assert "cd -- /workspaces/repo/nested-denied && WORKTREES=" in wrapped
