"""Strict-typed regressions for cross-repo stash/redirect handling and base-repo resolve."""

from __future__ import annotations

import argparse
import importlib.util
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from agent_worktrees import __main__ as cli
from agent_worktrees import config as cfg

pytestmark = pytest.mark.guard


def _load_cross_repo_guard() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "cross_repo_guard.py"
    spec = importlib.util.spec_from_file_location("cross_repo_guard_strict", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _load_cross_repo_guard()


@pytest.mark.parametrize(("command", "denied"), [
    ("git stash list", False),
    ("git stash list --oneline -n 5", False),
    ("git stash show --stat", False),
    ("git stash show -p stash@{{0}}", False),
    ("git stash list 2>&1", False),
    ("git grep '>' README.md", False),
    ("git stash", True),
    ("git stash pop", True),
    ("git stash list --output=out.txt", True),
    ("git stash list -- --output=out.txt", True),
    ("git stash list --ext-diff", True),
    ("git stash list > out.txt", True),
    ("git stash list >| out.txt", True),
    ("git stash list >& out.txt", True),
    ("git stash list &> out.txt", True),
    ("git stash list > '&notes.txt'", True),
    (r"git stash list > \&notes.txt", True),
    ("git stash list >& '1'", True),
    ("git stash list > '$notes'", True),
    (r"git stash list > \$notes", True),
    ("git stash list > $'notes.txt'", True),
    ("git stash list > %notes%", True),
    ("git stash list >\\\n| out.txt", True),
    (r"printf \>|git reset --hard", True),
    ('echo "$(true; git -C \'{root}\' switch main)"', True),
    ('echo \'$(true; git -C "{root}" switch main)\'', False),
    ('git stash list > "{root}/out.txt"', True),
    ('git stash list > "{outside}/out.txt"', False),
])
@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_git_stash_readonly_and_redirect_policy(
    tmp_path: Path, command: str, denied: bool, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(root),
        "toolArgs": {"command": command.format(root=root, outside=tmp_path / "outside")},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert bool(result) is denied


@pytest.mark.parametrize("escape", [r"\x2f", r"\057", r"\u002f", r"\U0000002f"])
@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_git_stash_list_ansi_c_encoded_absolute_target_from_outside_denies(
    tmp_path: Path, escape: str, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    target = str(root / "notes.txt").replace("\\", "/")
    if target.startswith("/"):
        encoded = escape + target[1:]
    else:
        first_enc = f"\\x{ord(target[0]):02x}" if escape == r"\x2f" else (
            f"\\{ord(target[0]):03o}" if escape == r"\057" else (
                f"\\u{ord(target[0]):04x}" if escape == r"\u002f" else f"\\U{ord(target[0]):08x}"
            )
        )
        encoded = first_enc + target[1:]
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(tmp_path),
        "toolArgs": {"command": f"git stash list > $'{encoded}'"},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert result is not None and result["permissionDecision"] == "deny"


@pytest.mark.parametrize("nul", [r"\0", r"\x00"])
@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_git_stash_list_ansi_c_nul_truncation_denies(
    tmp_path: Path, nul: str, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    target = str(root / "notes.txt").replace("\\", "/")
    prefix = str(root).replace("\\", "/")
    for cmd in (
        f"git stash list > $'{target}{nul}suffix'",
        f"git stash list > $'{target}{nul}\\uD800'",
        f"git stash list > $'{target}{nul}\\c\u00df'",
        f"git stash list > $'{target}{nul}\\c\u4e2d'",
        f"git stash list > $'{target}\\c\u0800ignored'",
        f"git stash list > $'{target}\\c@ignored'",
        f"git stash list > $'{target}{nul}\\c'suffix",
        f"git stash list > $'{prefix}/notes\\uD800'",
        f"git stash list > $'{prefix}/notes\\c\u00df'",
        f"git stash list > $'{prefix}/notes\\c\u4e2d'",
        f"git stash list > $'{prefix}{nul}ignored'/notes.txt",
    ):
        result = guard.decide({
            "toolName": "bash",
            "cwd": str(tmp_path),
            "toolArgs": {"command": cmd},
        }, env={}, home=tmp_path, guarded_roots=[row])
        assert result is not None and result["permissionDecision"] == "deny"
    # Relative redirect inside the guarded root with multi-byte \c escapes must also deny.
    for rel_cmd in (
        "git stash list > $'notes\\c\u00df'",
        "git stash list > $'notes\\c\u4e2d'",
        f"git stash list > $'notes.txt{nul}\\c\u00df'",
    ):
        result = guard.decide({
            "toolName": "bash",
            "cwd": str(root),
            "toolArgs": {"command": rel_cmd},
        }, env={}, home=tmp_path, guarded_roots=[row])
        assert result is not None and result["permissionDecision"] == "deny"


@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_git_stash_list_unquoted_posix_backslash_escape_denies(
    tmp_path: Path, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    posix_target = str(root / "notes.txt").replace("\\", "/")
    parts = posix_target.rsplit("/", 1)
    escaped_target = f"{parts[0]}/n\\otes.txt"
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(tmp_path),
        "toolArgs": {"command": f"git stash list > {escaped_target}"},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert result is not None and result["permissionDecision"] == "deny"


@pytest.mark.parametrize("encoded_e", [r"\xc3\xa9", r"\303\251", r"\u00e9", r"\xc3'$'\xa9"])
@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_git_stash_list_ansi_c_non_ascii_checkout_denies(
    tmp_path: Path, encoded_e: str, posture: str,
) -> None:
    root = tmp_path / "caf\u00e9"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "cafe",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    target = str(root / "notes.txt").replace("\\", "/").replace("\u00e9", encoded_e)
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(tmp_path),
        "toolArgs": {"command": f"git stash list > $'{target}'"},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert result is not None and result["permissionDecision"] == "deny"


@pytest.mark.parametrize(("command", "denied"), [
    (r"printf '%s' $'it\'s' | git switch main", True),
    (r"printf '%s' $'it\'s'; git -C '{root}' switch main", True),
    (r'''printf '%s' $'it\'s' "$(git -C '{root}' switch main)"''', True),
    (r"printf '%s' $'$(git switch main)'", False),
    (r"printf '%s' $'`git switch main`'", False),
])
@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_shell_ansi_c_escaped_apostrophe_does_not_hide_git_mutation(
    tmp_path: Path, command: str, denied: bool, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(root),
        "toolArgs": {"command": command.format(root=root)},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert bool(result and result["permissionDecision"] == "deny") is denied


@pytest.mark.parametrize("posture", ["reference", "worktree", "delegated"])
def test_deeply_nested_command_substitutions_beyond_eight_levels_deny(
    tmp_path: Path, posture: str,
) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    row: dict[str, Any] = {
        "name": "target",
        "path": str(root),
        "delegate": "agent-bridge" if posture == "delegated" else "none",
    }
    if posture != "delegated":
        row["posture"] = posture
    inner = f"git -C '{root}' switch main"
    cmd = inner
    for _ in range(10):
        cmd = f"echo $({cmd})"
    result = guard.decide({
        "toolName": "bash",
        "cwd": str(tmp_path),
        "toolArgs": {"command": cmd},
    }, env={}, home=tmp_path, guarded_roots=[row])
    assert result is not None and result["permissionDecision"] == "deny"


def test_worktree_posture_denial_names_operator_base_repo_remediation(tmp_path: Path) -> None:
    root = tmp_path / "target"
    (root / ".git").mkdir(parents=True)
    rows: list[dict[str, Any]] = [{
        "name": "target",
        "path": str(root),
        "delegate": "none",
        "posture": "worktree",
    }]
    decision = guard.decide({
        "toolName": "bash",
        "cwd": str(root),
        "toolArgs": {"command": "git switch main"},
    }, env={}, home=tmp_path, guarded_roots=rows)
    assert decision is not None and decision["permissionDecision"] == "deny"
    assert (
        f"agent-worktrees register 'target' --repo-dir '{root}' --base-repo"
        in decision["permissionDecisionReason"]
    )


def _resolve_args(**overrides: Any) -> argparse.Namespace:
    base: dict[str, Any] = {
        "json": False,
        "base": False,
        "new_worktree": False,
        "auto": False,
        "worktree_id": None,
        "machine": None,
        "environment": None,
        "target_no_mux": False,
        "no_mux": False,
        "dry_run": False,
        "recovery": False,
        "no_resume": False,
        "no_fast_forward": False,
        "profile": None,
        "copilot_args": [],
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_base_repo_honors_explicit_worktree_id_then_returns_to_base() -> None:
    """On a base_repo project, anchor mode uses _resolve_base_repo while an
    explicit --worktree-id takes precedence over the base-repo short-circuit."""
    config = SimpleNamespace(
        default_repo=SimpleNamespace(base_repo=True, anchor="/workspaces/demo"),
        machine="demo-host",
    )
    calls: list[tuple[str, str | None]] = []

    def fake_base(cfg_arg: object, args: argparse.Namespace, profile: object = None) -> int:
        calls.append(("base", args.worktree_id))
        return 0

    def fake_json(state: Any) -> int:
        calls.append(("json", state.worktree_id))
        return 0

    with patch.object(cfg, "load_config", return_value=config), \
         patch.object(cfg, "peek_base_repo", return_value=True), \
         patch.object(cli, "_resolve_profile", return_value=None), \
         patch.object(cli, "_resolve_base_repo", side_effect=fake_base), \
         patch("agent_worktrees.resolve_cli._resolve_json_mode", side_effect=fake_json):
        assert cli.cmd_resolve(_resolve_args(json=True, dry_run=True, base=True)) == 0
        assert cli.cmd_resolve(_resolve_args(json=True, dry_run=True, worktree_id="wt-explicit")) == 0
        assert cli.cmd_resolve(_resolve_args(json=True, dry_run=True, base=True)) == 0

    assert calls == [("base", None), ("json", "wt-explicit"), ("base", None)]
