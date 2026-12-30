"""Tests for Python-free POSIX shell receiving-policy snapshot collection and evaluation (#17851)."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from repository_policy import AgentHostingDenied, AgentHostingError, RepositoryPolicyError
from repository_policy.receiving import (
    build_receiving_policy_check,
    resolve_receiving_policy_output,
)
from repository_policy.receiving_snapshot import (
    MAX_POLICY_FILE_BYTES,
    SNAPSHOT_HEADER,
    build_receiving_policy_snapshot_command,
    evaluate_receiving_policy_snapshot,
)

CANONICAL = ".copilot-extensions/agent-worktrees/config.yaml"
LEGACY = ".agent-worktrees/config.yaml"
OLDEST = ".agent-worktrees.yaml"
OVERLAY = ".copilot-extensions/agent-worktrees/marketplaces/selected/config.yaml"


def _ctx(marketplace_id: str = "selected") -> str:
    return json.dumps({
        "schema": "agent-bridge.receiving-policy",
        "version": 1,
        "marketplaceId": marketplace_id,
    }, separators=(",", ":"))


def _encode(data: bytes, encoding: str) -> str:
    if encoding == "base64":
        return base64.b64encode(data).decode("ascii")
    return " ".join(f"{b:02x}" for b in data)


def _snapshot(
    root: str,
    files: list[tuple[str, bytes]],
    *,
    encoding: str = "base64",
    crlf: bool = False,
) -> str:
    sep = "\r\n" if crlf else "\n"
    lines = [
        SNAPSHOT_HEADER,
        f"ENC {encoding}",
        "ROOT_BEGIN",
        _encode(root.encode("utf-8"), encoding),
        "ROOT_END",
    ]
    for rel, data in files:
        lines.append(f"FILE_BEGIN {rel}")
        lines.append(_encode(data, encoding))
        lines.append(f"FILE_END {rel}")
    lines.append("END")
    return sep.join(lines) + sep


@pytest.mark.parametrize("encoding", ["base64", "hex"])
@pytest.mark.parametrize("crlf", [False, True])
def test_snapshot_evaluator_allows_absent_empty_and_true_policies(
    encoding: str, crlf: bool,
) -> None:
    snap_absent = _snapshot("/workspaces/repo", [], encoding=encoding, crlf=crlf)
    res_absent = resolve_receiving_policy_output(snap_absent, _ctx(), operation="launch")
    assert res_absent == {
        "version": 1,
        "repository": "/workspaces/repo",
        "expose_agent": None,
        "sources": [],
        "denied_by": [],
        "allowed": True,
    }

    snap_empty = _snapshot("/workspaces/repo", [(CANONICAL, b"")], encoding=encoding, crlf=crlf)
    res_empty = resolve_receiving_policy_output(snap_empty, _ctx(), operation="launch")
    assert res_empty["expose_agent"] is None
    assert res_empty["sources"] == [f"/workspaces/repo/{CANONICAL}"]

    snap_true = _snapshot(
        "/workspaces/repo",
        [(LEGACY, b"expose_agent: true\n")],
        encoding=encoding,
        crlf=crlf,
    )
    res_true = resolve_receiving_policy_output(snap_true, _ctx(""), operation="launch")
    assert res_true["expose_agent"] is True
    assert res_true["sources"] == [f"/workspaces/repo/{LEGACY}"]


def test_snapshot_evaluator_enforces_base_and_overlay_denial_equivalence() -> None:
    snap_base_deny = _snapshot(
        "/workspaces/repo",
        [(CANONICAL, b"expose_agent: false\n"), (OVERLAY, b"expose_agent: true\n")],
    )
    with pytest.raises(AgentHostingDenied) as exc_base:
        evaluate_receiving_policy_snapshot(snap_base_deny, _ctx("selected"), operation="resume")
    assert f"/workspaces/repo/{CANONICAL}" in str(exc_base.value)

    snap_overlay_deny = _snapshot(
        "/workspaces/repo",
        [(CANONICAL, b"expose_agent: true\n"), (OVERLAY, b"expose_agent: false\n")],
    )
    with pytest.raises(AgentHostingDenied) as exc_ov:
        evaluate_receiving_policy_snapshot(snap_overlay_deny, _ctx("selected"), operation="launch")
    assert f"/workspaces/repo/{OVERLAY}" in str(exc_ov.value)


@pytest.mark.parametrize("raw_yaml", [
    b'expose_agent: "false"\n',
    b"expose_agent: null\n",
    b"expose_agent: [\n",
    b"- expose_agent: false\n",
    b"expose_agent: false\nexpose_agent: true\n",
    b"\xff\xfe",
])
def test_snapshot_evaluator_refuses_malformed_duplicate_and_non_utf8_yaml(raw_yaml: bytes) -> None:
    snap = _snapshot("/workspaces/repo", [(CANONICAL, raw_yaml)])
    with pytest.raises(RepositoryPolicyError, match="config.yaml"):
        evaluate_receiving_policy_snapshot(snap, _ctx())


def test_snapshot_evaluator_rejects_boundary_violations_without_echoing_contents() -> None:
    secret_marker = "TOP_SECRET_MARKER_VALUE"
    # Unexpected marketplace overlay
    other_overlay = ".copilot-extensions/agent-worktrees/marketplaces/other/config.yaml"
    with pytest.raises(RepositoryPolicyError, match="Unexpected policy source") as exc_other:
        evaluate_receiving_policy_snapshot(
            _snapshot("/workspaces/repo", [(other_overlay, secret_marker.encode())]),
            _ctx("selected"),
        )
    assert secret_marker not in str(exc_other.value)

    # Duplicate base files
    with pytest.raises(RepositoryPolicyError, match="multiple base files"):
        evaluate_receiving_policy_snapshot(
            _snapshot("/workspaces/repo", [(CANONICAL, b"expose_agent: true\n"), (LEGACY, b"expose_agent: true\n")]),
            _ctx("selected"),
        )

    # Oversize policy file (> 256 KiB)
    oversize = b"# " + b"x" * (MAX_POLICY_FILE_BYTES + 16) + b"\n"
    with pytest.raises(RepositoryPolicyError, match="byte limit"):
        evaluate_receiving_policy_snapshot(
            _snapshot("/workspaces/repo", [(CANONICAL, oversize)]),
            _ctx("selected"),
        )

    # Truncated / missing END
    truncated = _snapshot("/workspaces/repo", []).removesuffix("END\n")
    with pytest.raises(RepositoryPolicyError, match="truncated"):
        evaluate_receiving_policy_snapshot(truncated, _ctx("selected"))

    # Trailing garbage after END
    trailing = _snapshot("/workspaces/repo", []) + "EXTRA\n"
    with pytest.raises(RepositoryPolicyError, match="trailing"):
        evaluate_receiving_policy_snapshot(trailing, _ctx("selected"))


def test_build_receiving_policy_check_keeps_default_command_and_supports_shell_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "repository_policy.receiving.build_receiving_policy_archive",
        lambda: ("pass", b"archive-bytes"),
    )
    default_cmd, _payload = build_receiving_policy_check("/workspaces/repo", _ctx())
    assert default_cmd.startswith("cd -- /workspaces/repo && python3 -I -S -c ")

    fallback_cmd, fallback_payload = build_receiving_policy_check(
        "/workspaces/repo", _ctx(), text_transport=True, allow_shell_snapshot=True,
    )
    assert "cd -- /workspaces/repo && if command -v python3" in fallback_cmd
    assert "python3 -I -S -c" in fallback_cmd
    assert SNAPSHOT_HEADER in fallback_cmd
    assert fallback_payload


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell guest execution runs on Linux/macOS")
def test_shell_snapshot_executes_end_to_end_without_python3_in_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prove the combined fallback command works with python3 absent from PATH."""
    monkeypatch.setattr(
        "repository_policy.receiving.build_receiving_policy_archive",
        lambda: ("raise SystemExit('python3 should not run')", b"archive-bytes"),
    )
    sh = shutil.which("sh")
    assert sh is not None
    # Build a minimal PATH directory containing only core POSIX utilities (NO python3!).
    bin_dir = tmp_path / "no-python-bin"
    bin_dir.mkdir()
    for tool in ("sh", "cat", "dd", "wc", "tr", "base64", "od", "printf"):
        found = shutil.which(tool)
        if found:
            (bin_dir / tool).symlink_to(found)
    assert not (bin_dir / "python3").exists()

    repo = tmp_path / "actual checkout"
    subdir = repo / "apps" / "sample"
    subdir.mkdir(parents=True)
    (repo / ".git").mkdir()

    # 1. Allowed (no policy) from contained subdir -> resolves repo root.
    cmd, payload = build_receiving_policy_check(
        str(subdir), _ctx("selected"), text_transport=True, allow_shell_snapshot=True,
    )
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}
    res = subprocess.run([sh, "-c", cmd], input=payload, capture_output=True, env=env, timeout=15)
    assert res.returncode == 0, res.stderr.decode()
    resolved = resolve_receiving_policy_output(res.stdout.decode(), _ctx("selected"))
    assert resolved["allowed"] is True
    assert resolved["repository"] == str(repo.resolve())
    assert resolved["sources"] == []

    # 2. Canonical base allow + overlay deny -> AgentHostingDenied!
    base_cfg = repo / CANONICAL
    base_cfg.parent.mkdir(parents=True)
    base_cfg.write_text("expose_agent: true\n", encoding="utf-8")
    ov_cfg = repo / OVERLAY
    ov_cfg.parent.mkdir(parents=True)
    ov_cfg.write_text("expose_agent: false\n", encoding="utf-8")

    res2 = subprocess.run([sh, "-c", cmd], input=payload, capture_output=True, env=env, timeout=15)
    assert res2.returncode == 0, res2.stderr.decode()
    with pytest.raises(AgentHostingDenied, match="marketplaces/selected/config.yaml"):
        resolve_receiving_policy_output(res2.stdout.decode(), _ctx("selected"))

    # 3. Symlinked policy file fails closed (exit 3) so external guest files never leave guest.
    secret = tmp_path / "outside.yaml"
    secret.write_text("expose_agent: true\n", encoding="utf-8")
    ov_cfg.unlink()
    ov_cfg.symlink_to(secret)
    res3 = subprocess.run([sh, "-c", cmd], input=payload, capture_output=True, env=env, timeout=15)
    assert res3.returncode == 3
    assert b"symlink_unsupported" in res3.stderr

    # 4. Nested .git file (worktree pointer) takes precedence over parent .git.
    ov_cfg.unlink()
    nested = repo / "nested-wt"
    nested_sub = nested / "pkg"
    nested_sub.mkdir(parents=True)
    (nested / ".git").write_text("gitdir: ../.git/worktrees/nested\n", encoding="utf-8")
    base_cfg.write_text("expose_agent: false\n", encoding="utf-8")
    nested_cmd = build_receiving_policy_snapshot_command(str(nested_sub), _ctx("selected"))
    res4 = subprocess.run([sh, "-c", nested_cmd], capture_output=True, env=env, timeout=15)
    assert res4.returncode == 0, res4.stderr.decode()
    resolved4 = resolve_receiving_policy_output(res4.stdout.decode(), _ctx("selected"))
    assert resolved4["repository"] == str(nested.resolve())

    # 5. Unreadable policy directory fails closed (exit 3), never treated as absent.
    bad_dir = nested / CANONICAL
    bad_dir.parent.mkdir(parents=True)
    bad_dir.mkdir()
    res5 = subprocess.run([sh, "-c", nested_cmd], capture_output=True, env=env, timeout=15)
    assert res5.returncode == 3
    assert b"unreadable" in res5.stderr

    # 6. Broken python3 shim falls back cleanly to shell snapshot.
    broken_py = bin_dir / "python3"
    broken_py.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    broken_py.chmod(0o755)
    bad_dir.rmdir()
    cmd_broken, payload_broken = build_receiving_policy_check(
        str(nested_sub), _ctx("selected"), text_transport=True, allow_shell_snapshot=True,
    )
    res6 = subprocess.run(
        [sh, "-c", cmd_broken], input=payload_broken, capture_output=True, env=env, timeout=15,
    )
    assert res6.returncode == 0, res6.stderr.decode()
    assert resolve_receiving_policy_output(res6.stdout.decode(), _ctx("selected"))["allowed"] is True
    assert os.path.exists(str(broken_py))


def test_malformed_yaml_does_not_leak_policy_contents_in_diagnostics() -> None:
    secret_marker = "SECRET_YAML_TOKEN_98765"
    malformed = f"expose_agent: [unclosed\n# {secret_marker}\n".encode("utf-8")
    snap = _snapshot("/workspaces/repo", [(CANONICAL, malformed)])
    with pytest.raises(RepositoryPolicyError, match="config.yaml") as exc_info:
        evaluate_receiving_policy_snapshot(snap, _ctx("selected"))
    assert secret_marker not in str(exc_info.value)
    assert exc_info.value.__cause__ is not None
    assert secret_marker not in str(exc_info.value.__cause__)
    assert exc_info.value.__cause__.__cause__ is None


def test_two_max_size_hex_encoded_policy_files_fit_within_snapshot_budget() -> None:
    prefix = b"expose_agent: true\n# "
    pad = b"a" * (MAX_POLICY_FILE_BYTES - len(prefix) - 1) + b"\n"
    full_file = prefix + pad
    assert len(full_file) == MAX_POLICY_FILE_BYTES
    snap = _snapshot(
        "/workspaces/repo",
        [(CANONICAL, full_file), (OVERLAY, full_file)],
        encoding="hex",
    )
    res = evaluate_receiving_policy_snapshot(snap, _ctx("selected"))
    assert res["allowed"] is True
    assert res["expose_agent"] is True
    assert res["sources"] == [f"/workspaces/repo/{CANONICAL}", f"/workspaces/repo/{OVERLAY}"]


def test_summarize_receiving_policy_error_discards_partial_snapshot_payloads() -> None:
    from repository_policy.receiving import summarize_receiving_policy_error

    secret_yaml = b"expose_agent: true\n# SECRET_BASE_CONTENT\n"
    encoded_secret = base64.b64encode(secret_yaml).decode("ascii")
    partial_stdout = "\n".join([
        SNAPSHOT_HEADER,
        "ENC base64",
        "ROOT_BEGIN",
        base64.b64encode(b"/workspaces/repo").decode("ascii"),
        "ROOT_END",
        f"FILE_BEGIN {CANONICAL}",
        encoded_secret,
        f"FILE_END {CANONICAL}",
        f"ERR symlink_unsupported {OVERLAY}",
    ])
    # Even when stderr is empty and stdout holds partial base64 + ERR line, base64 never leaks.
    summary_stdout_only = summarize_receiving_policy_error(partial_stdout, "", 3)
    assert "symlink_unsupported" in summary_stdout_only
    assert encoded_secret not in summary_stdout_only
    assert SNAPSHOT_HEADER not in summary_stdout_only

    # When stderr carries the ERR line, stderr is returned without stdout payload.
    summary_stderr = summarize_receiving_policy_error(
        partial_stdout, f"ERR symlink_unsupported {OVERLAY}\n", 3,
    )
    assert summary_stderr == f"ERR symlink_unsupported {OVERLAY}"
    assert encoded_secret not in summary_stderr

