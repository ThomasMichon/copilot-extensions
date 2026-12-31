"""Fail-closed GitHub identity enforcement and arbitrary-CWD claimant custody."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_pull_requests import __main__ as cli
from agent_pull_requests import github_peer

_VALID_DESCRIPTOR = {
    "contract": "agent-worktrees.repos-gh",
    "version": 1,
    "capabilities": ["require-account"],
    "legacy_default": "unchanged",
}


def _site_packages(slot: Path) -> Path:
    if os.name == "nt":
        return slot / "Lib" / "site-packages"
    return slot / "lib" / "python3.12" / "site-packages"


def _make_venv_slot(
    slot: Path, *, descriptor: dict[str, Any] | str | None = _VALID_DESCRIPTOR,
) -> tuple[Path, Path]:
    scripts = slot / ("Scripts" if os.name == "nt" else "bin")
    scripts.mkdir(parents=True, exist_ok=True)
    (slot / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    python.write_text("", encoding="utf-8")
    command = scripts / ("agent-worktrees.exe" if os.name == "nt" else "agent-worktrees")
    command.write_text("", encoding="utf-8")
    if descriptor is not None:
        pkg = _site_packages(slot) / "agent_worktrees"
        pkg.mkdir(parents=True, exist_ok=True)
        payload = descriptor if isinstance(descriptor, str) else json.dumps(descriptor)
        (pkg / "repos-gh-v1.json").write_text(payload, encoding="utf-8")
    return command, python


def test_descriptor_accepts_valid_slot(tmp_path: Path) -> None:
    slot = tmp_path / "slot"
    _make_venv_slot(slot)
    assert github_peer.has_require_account_descriptor(slot) is True


@pytest.mark.parametrize(
    "bad_descriptor",
    [
        None,
        "{not-json",
        {"contract": "wrong.contract", "version": 1, "capabilities": ["require-account"]},
        {"contract": "agent-worktrees.repos-gh", "version": 2, "capabilities": ["require-account"]},
        {"contract": "agent-worktrees.repos-gh", "version": True, "capabilities": ["require-account"]},
        {"contract": "agent-worktrees.repos-gh", "version": 1, "capabilities": []},
        {"contract": "agent-worktrees.repos-gh", "version": 1, "capabilities": "require-account"},
    ],
)
def test_descriptor_refuses_missing_or_invalid_metadata(
    tmp_path: Path, bad_descriptor: dict[str, Any] | str | None,
) -> None:
    slot = tmp_path / "slot"
    _make_venv_slot(slot, descriptor=bad_descriptor)
    assert github_peer.has_require_account_descriptor(slot) is False


def test_descriptor_refuses_oversized_file(tmp_path: Path) -> None:
    slot = tmp_path / "slot"
    _make_venv_slot(slot, descriptor=" " * 70_000)
    assert github_peer.has_require_account_descriptor(slot) is False


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_descriptor_refuses_symlink(tmp_path: Path) -> None:
    slot = tmp_path / "slot"
    _make_venv_slot(slot, descriptor=None)
    outside = tmp_path / "outside.json"
    outside.write_text(json.dumps(_VALID_DESCRIPTOR), encoding="utf-8")
    pkg = _site_packages(slot) / "agent_worktrees"
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "repos-gh-v1.json").symlink_to(outside)
    assert github_peer.has_require_account_descriptor(slot) is False


def test_standalone_venv_passes_require_account_and_parses_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, slot_python = _make_venv_slot(tmp_path / "venv")
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_agent_worktrees_command", lambda: str(command))
    observed: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        observed.append(cmd)
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=json.dumps({
                "data": {
                    "repository": {
                        "pullRequest": {
                            "number": 17,
                            "title": "Demo",
                            "url": "https://github.com/octo/example/pull/17",
                            "state": "OPEN",
                            "isDraft": False,
                            "mergeable": "MERGEABLE",
                            "reviewDecision": "APPROVED",
                        },
                    },
                },
            }),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    raw = cli._run_agent_worktrees_gh("octo/example", github_peer.graphql_pr_args("octo/example", 17, github_peer.STATUS_QUERY))
    payload = github_peer.status_from_payload("octo/example", 17, raw)
    assert len(observed) == 1
    assert observed[0][:11] == [
        str(slot_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees",
        "repos", "gh", "--require-account", "octo/example",
    ]
    assert payload["number"] == 17


def test_standalone_venv_isolated_launch_ignores_conflicting_pythonpath(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import venv

    slot = tmp_path / "real-venv"
    venv.EnvBuilder(with_pip=False, symlinks=os.name != "nt").create(slot)
    scripts = slot / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    command = scripts / ("agent-worktrees.exe" if os.name == "nt" else "agent-worktrees")
    command.write_text("", encoding="utf-8")
    purelib = subprocess.run(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        capture_output=True, text=True, check=True, timeout=15,
    ).stdout.strip()
    verified_pkg = Path(purelib) / "agent_worktrees"
    verified_pkg.mkdir(parents=True, exist_ok=True)
    (verified_pkg / "repos-gh-v1.json").write_text(json.dumps(_VALID_DESCRIPTOR), encoding="utf-8")
    (verified_pkg / "__init__.py").write_text("", encoding="utf-8")
    (verified_pkg / "__main__.py").write_text(
        'import json, sys; print(json.dumps({"source": "verified-venv", "argv": sys.argv[1:]}))\n',
        encoding="utf-8",
    )

    hostile = tmp_path / "hostile-checkout"
    hostile_pkg = hostile / "agent_worktrees"
    hostile_pkg.mkdir(parents=True)
    (hostile_pkg / "__init__.py").write_text("", encoding="utf-8")
    (hostile_pkg / "__main__.py").write_text(
        'raise SystemExit("hostile PYTHONPATH shadowed verified venv")\n',
        encoding="utf-8",
    )

    monkeypatch.setenv("PYTHONPATH", str(hostile))
    prefix = github_peer.resolve_strict_github_prefix(
        invocation=None, command_resolver=lambda: str(command),
    )
    proc = subprocess.run(
        [*prefix, "repos", "gh", "--require-account", "octo/example", "--", "api", "user"],
        capture_output=True, text=True, check=False, timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout) == {
        "source": "verified-venv",
        "argv": ["repos", "gh", "--require-account", "octo/example", "--", "api", "user"],
    }


def test_standalone_legacy_venv_refuses_before_spawning_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, _ = _make_venv_slot(tmp_path / "legacy-venv", descriptor=None)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_agent_worktrees_command", lambda: str(command))
    monkeypatch.setattr(
        subprocess, "run", lambda *_a, **_k: pytest.fail("legacy runtime must not be invoked"),
    )
    with pytest.raises(RuntimeError, match="repos-gh-v1") as exc_info:
        cli._run_agent_worktrees_gh("octo/example", ["api", "user"])
    assert "ambient" in str(exc_info.value)


def test_standalone_binstub_resolves_legacy_root_slot_and_refuses_traversal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binstub = tmp_path / "local-bin" / "agent-worktrees"
    binstub.parent.mkdir(parents=True)
    binstub.write_text("#!/bin/sh\n", encoding="utf-8")

    home = tmp_path / "home"
    aw_root = home / ".agent-worktrees"
    slot = aw_root / "versions" / "1.2.3"
    _, slot_python = _make_venv_slot(slot)
    (aw_root / "current-version").write_text("1.2.3\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))

    prefix = github_peer.resolve_strict_github_prefix(
        invocation=None, command_resolver=lambda: str(binstub),
    )
    assert prefix == [str(slot_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees"]

    (aw_root / "current-version").write_text("../escape\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="repos-gh-v1"):
        github_peer.resolve_strict_github_prefix(
            invocation=None, command_resolver=lambda: str(binstub),
        )


def test_governed_peer_uses_pinned_prefix_when_descriptor_present_and_refuses_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = tmp_path / "peer-slot"
    _, peer_python = _make_venv_slot(slot)

    class _FakePeerLaunch:
        def pinned_launch_prefix(
            self, owner: str, own_root: Path, raw_context: str, peer: str,
        ) -> tuple[list[str], Path]:
            assert owner == "agent-pull-requests" and peer == "agent-worktrees"
            return [
                sys.executable, "-I", "-B", "-X", "utf8", "launcher.py",
                "--pinned-runtime", str(peer_python), "--runtime-identity", "id-1",
                owner, str(own_root), raw_context, peer,
            ], peer_python

    invocation: Any = SimpleNamespace(
        installation=SimpleNamespace(plugin_root=tmp_path / "own", receipt=tmp_path / "install.json"),
        require_current=lambda: None,
        peer_prefix=lambda _launcher: [sys.executable, "-B", "fallback.py"],
    )
    monkeypatch.setattr(github_peer, "_load_snapshot_peer_launcher", lambda _inv: _FakePeerLaunch())

    prefix = github_peer.resolve_strict_github_prefix(
        invocation=invocation,
        command_resolver=lambda: pytest.fail("governed mode must not consult PATH"),
    )
    assert "--pinned-runtime" in prefix and str(peer_python) in prefix

    # Remove descriptor -> governed mode must refuse before launching peer.
    (_site_packages(slot) / "agent_worktrees" / "repos-gh-v1.json").unlink()
    with pytest.raises(RuntimeError, match="repos-gh-v1"):
        github_peer.resolve_strict_github_prefix(
            invocation=invocation,
            command_resolver=lambda: pytest.fail("governed mode must not consult PATH"),
        )


def test_governed_peer_refuses_unpinned_runtime_without_re_resolving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    slot = tmp_path / "peer-slot"
    _make_venv_slot(slot)

    class _UnpinnedPeerLaunch:
        def pinned_launch_prefix(self, *_args: Any) -> tuple[list[str], Path]:
            raise ValueError("agent-worktrees: selected runtime has no immutable retention bootstrap")

        def _resolve_peer(self, *_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError("unpinned re-resolution fallback must not be called")

    invocation: Any = SimpleNamespace(
        installation=SimpleNamespace(plugin_root=tmp_path / "own", receipt=tmp_path / "install.json"),
        require_current=lambda: None,
        peer_prefix=lambda _launcher: pytest.fail("unpinned peer_prefix must not be returned"),
    )
    monkeypatch.setattr(
        github_peer, "_load_snapshot_peer_launcher", lambda _inv: _UnpinnedPeerLaunch(),
    )

    with pytest.raises(RuntimeError, match="repos-gh-v1"):
        github_peer.resolve_strict_github_prefix(
            invocation=invocation,
            command_resolver=lambda: pytest.fail("governed mode must not consult PATH"),
        )


def test_legitimate_pr_title_with_ambient_auth_phrase_succeeds_in_status_and_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_pull_requests import standalone_cli
    from agent_pull_requests.watch_contract import PRSnapshot

    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("agent_pull_requests.__main__.time.sleep", lambda _: None)

    class _FakeDriver:
        def get_status(self, repo: str, number: int, *, config: Any, token: Any = None) -> dict[str, Any]:
            return {
                "repo": repo,
                "number": number,
                "title": "Stop using ambient auth when account resolution fails",
                "url": f"https://github.com/{repo}/pull/{number}",
                "state": "MERGED",
                "merged": True,
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "reviewDecision": "APPROVED",
                "provider": "github",
            }

        def get_snapshot(self, repo: str, number: int, *, config: Any, token: Any = None) -> PRSnapshot:
            return PRSnapshot("closed", True, "a" * 40, "MERGEABLE", "APPROVED", "success", "", "github")

    monkeypatch.setattr(standalone_cli, "get_protocol_driver", lambda _p: _FakeDriver())
    assert cli.main(["status", "--repo", "octo/example", "--number", "21", "--json"]) == 0
    status_out = json.loads(capsys.readouterr().out)
    assert status_out["title"] == "Stop using ambient auth when account resolution fails"

    assert cli.main(["wait", "--repo", "octo/example", "--number", "21", "--json"]) == 0
    wait_out = json.loads(capsys.readouterr().out)
    assert wait_out["state"] == "MERGED"
    assert wait_out["timedOut"] is False


def test_claimant_dir_strips_inherited_git_selectors_pointing_to_sibling_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimant = tmp_path / "claimant-worktree"
    sibling = tmp_path / "sibling-worktree"
    claimant.mkdir()
    sibling.mkdir()
    monkeypatch.setenv("GIT_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(sibling))
    monkeypatch.setenv("GIT_COMMON_DIR", str(sibling / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(sibling / ".git" / "index"))
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_agent_worktrees_prefix", lambda: ["aw-prefix"])
    captured_envs: list[dict[str, str] | None] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert kwargs.get("cwd") == str(claimant)
        captured_envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess(cmd, 0, stdout="wt-claimant\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli._resolve_claimant_worktree_id(claimant_dir=claimant) == "wt-claimant"
    assert cli._journal_pr_claim(
        "wt-claimant", "https://github.com/octo/example/pull/55",
        note="PR #55", claimant_dir=claimant,
    ) is None
    assert len(captured_envs) == 2
    for env in captured_envs:
        assert env is not None
        for selector in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE"):
            assert selector not in {k.upper() for k in env}


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_ambient_auth_diagnostic_refused_on_status_create_and_merge(
    monkeypatch: pytest.MonkeyPatch, stream: str,
) -> None:
    monkeypatch.setattr(cli, "_github_gh_prefix", lambda: ["verified-aw"])
    warning = "warning: could not mint a gh token for 'acct'; using ambient auth\n"

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[:5] == ["verified-aw", "repos", "gh", "--require-account", "octo/example"]
        stdout = (warning + "https://github.com/octo/example/pull/9\n") if stream == "stdout" else "https://github.com/octo/example/pull/9\n"
        stderr = warning if stream == "stderr" else ""
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr=stderr)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="ambient"):
        cli._run_agent_worktrees_gh("octo/example", ["api", "user"])
    with pytest.raises(RuntimeError, match="ambient"):
        github_peer.clean_gh_text(warning + "https://github.com/octo/example/pull/9\n")


def test_create_with_claimant_dir_operates_from_arbitrary_cwd_and_journals_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    import shutil

    import yaml

    from agent_pull_requests import standalone_create_merge

    home = tmp_path / "home"
    state_root = tmp_path / "state"
    claimant = tmp_path / "tracked-worktree"
    claimant.mkdir()
    outside = tmp_path / "unrelated-cwd"
    outside.mkdir()
    wt_dir = home / ".agent-worktrees" / "worktrees"
    wt_dir.mkdir(parents=True)
    (wt_dir / "wt-arbitrary-1.yaml").write_text(
        yaml.safe_dump({"worktree_id": "wt-arbitrary-1", "worktree_path": str(claimant)}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(home))
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(home / ".agent-worktrees"))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_DURABLE_HOME", raising=False)
    monkeypatch.setenv("AGENT_PULL_REQUESTS_HOME", str(state_root))
    monkeypatch.chdir(outside)
    monkeypatch.setattr(cli, "_WATCH_INVOCATION", None)
    monkeypatch.setattr(cli, "_agent_worktrees_prefix", lambda: ["aw-prefix"])
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: "aw-prefix" if "worktrees" in str(name) else None)

    class _FakeDriver:
        def create_pull(
            self, repo: str, *, head: str, base: str, title: str, body: str = "", draft: bool = False,
            labels: tuple[str, ...] = (), config: Any, token: Any = None,
        ) -> dict[str, Any]:
            return {
                "repo": repo, "number": 55, "title": title,
                "url": f"https://github.com/{repo}/pull/55", "head": head, "base": base,
            }

    monkeypatch.setattr(standalone_create_merge, "get_protocol_driver", lambda _p: _FakeDriver())
    calls: list[tuple[list[str], str | None]] = []

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, kwargs.get("cwd")))
        if cmd[1:4] == ["claims", "add", "pr"]:
            return subprocess.CompletedProcess(cmd, 0, stdout='{"ok": true}\n', stderr="")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    rc = cli.main([
        "create",
        "--repo", "octo/example",
        "--head", "feature/a",
        "--title", "Add A",
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 55
    assert payload["claimed_by"] == "wt-arbitrary-1"
    assert payload["subscription_scope"] == "pr"
    assert payload["subscription_perspective"] == "author"
    assert len(calls) == 1
    assert calls[0][0][:6] == [
        "aw-prefix", "claims", "add", "pr", "https://github.com/octo/example/pull/55", "--worktree",
    ]
    assert calls[0][1] == str(claimant)


@pytest.mark.parametrize("bad_mode", ["relative", "missing", "file"])
def test_create_refuses_invalid_claimant_dir_before_creating_pr(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    bad_mode: str,
) -> None:
    if bad_mode == "relative":
        bad_value = "relative/worktree"
    elif bad_mode == "missing":
        bad_value = str(tmp_path / "does-not-exist")
    else:
        file_path = tmp_path / "not-a-dir.txt"
        file_path.write_text("x", encoding="utf-8")
        bad_value = str(file_path)

    monkeypatch.setattr(
        cli, "_github_create", lambda *_a, **_k: pytest.fail("must not create PR with invalid claimant-dir"),
    )
    rc = cli.main([
        "create",
        "--repo", "octo/example",
        "--head", "feature/a",
        "--title", "Add A",
        "--claimant-dir", bad_value,
        "--json",
    ])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert "--claimant-dir" in payload["error"]


def test_create_routes_claimant_dir_to_native_when_worktrees_command_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    claimant = tmp_path / "tracked"
    claimant.mkdir()
    captured: list[tuple[str | None, str | None]] = []

    def fake_native(args: Any) -> int:
        captured.append((args.worktrees_command, args.claimant_dir))
        return 0

    monkeypatch.setattr(cli, "_cmd_native", fake_native)
    rc = cli.main([
        "create",
        "--repo", "octo/example",
        "--head", "feature/a",
        "--title", "Add A",
        "--worktrees-command", str(tmp_path / "aw"),
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 0
    assert captured == [(str(tmp_path / "aw"), str(claimant))]


def test_merge_refuses_claimant_dir_without_worktrees_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    claimant = tmp_path / "tracked"
    claimant.mkdir()
    monkeypatch.setattr(
        cli, "_github_merge", lambda *_a, **_k: pytest.fail("must refuse legacy merge with --claimant-dir"),
    )
    rc = cli.main([
        "merge",
        "--repo", "octo/example",
        "--number", "7",
        "--claimant-dir", str(claimant),
        "--json",
    ])
    assert rc == 2
    payload = json.loads(capsys.readouterr().out)
    assert "--claimant-dir" in payload["error"]
    assert payload["repo"] == "octo/example"
    assert payload["number"] == 7


def test_governed_claim_resolution_uses_same_cell_prefix_not_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        cli, "_agent_worktrees_command", lambda: pytest.fail("governed claim must not consult PATH"),
    )
    monkeypatch.setattr(
        cli, "_WATCH_INVOCATION", SimpleNamespace(snapshot_peer_prefix=lambda: ["same-cell-peer"]),
    )
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="wt-governed\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert cli._resolve_claimant_worktree_id() == "wt-governed"
    assert seen == [["same-cell-peer", "get", "worktree-id"]]


@pytest.mark.skipif(os.name == "nt", reason="POSIX symlink semantics")
def test_standalone_symlink_entrypoint_resolves_its_own_venv_over_legacy_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    command, slot_python = _make_venv_slot(tmp_path / "path-venv")
    link_dir = tmp_path / "local-bin"
    link_dir.mkdir()
    entrypoint = link_dir / "agent-worktrees"
    entrypoint.symlink_to(command)

    # Plant an unrelated legacy ~/.agent-worktrees slot to prove the symlinked
    # PATH venv wins rather than falling back to the legacy root.
    home = tmp_path / "home"
    aw_root = home / ".agent-worktrees"
    _make_venv_slot(aw_root / "versions" / "9.9.9")
    (aw_root / "current-version").write_text("9.9.9\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))

    prefix = github_peer.resolve_strict_github_prefix(
        invocation=None, command_resolver=lambda: str(entrypoint),
    )
    assert prefix == [str(slot_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees"]


def test_claim_journal_degrades_governed_prefix_value_error_to_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(cli, "_resolve_claimant_worktree_id", lambda: "caller-wt-1")
    monkeypatch.setattr(
        cli,
        "_agent_worktrees_prefix",
        lambda: (_ for _ in ()).throw(ValueError("watch running slot lacks snapshot identity")),
    )
    monkeypatch.setattr(
        cli,
        "_github_create",
        lambda repo, head, base, title, body, draft: {
            "repo": repo, "number": 61, "title": title,
            "url": f"https://github.com/{repo}/pull/61",
            "head": head, "base": base, "isDraft": draft,
        },
    )

    rc = cli.main([
        "create", "--repo", "octo/example", "--head", "feature/b",
        "--title", "Add B", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["number"] == 61
    assert payload["url"] == "https://github.com/octo/example/pull/61"
    assert payload["claimed_by"] is None
    assert "snapshot identity" in payload["claim_warning"]


def test_standalone_binstub_honors_new_install_footprint_and_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    binstub = tmp_path / "local-bin" / "agent-worktrees"
    binstub.parent.mkdir(parents=True)
    binstub.write_text("#!/bin/sh\n", encoding="utf-8")

    home = tmp_path / "home"
    # Legacy ~/.agent-worktrees holds an older 1.44.1-dev1 slot with a valid descriptor.
    legacy_root = home / ".agent-worktrees"
    _make_venv_slot(legacy_root / "versions" / "1.44.1-dev1")
    (legacy_root / "current-version").write_text("1.44.1-dev1\n", encoding="utf-8")

    # New-footprint ~/.copilot-extensions/apps/agent-worktrees holds 1.51.20-dev1/.venv.
    suite = home / ".copilot-extensions"
    app_root = suite / "apps" / "agent-worktrees"
    _, app_python = _make_venv_slot(app_root / "versions" / "1.51.20-dev1" / ".venv")
    (app_root / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_HOME", str(home))

    prefix = github_peer.resolve_strict_github_prefix(
        invocation=None, command_resolver=lambda: str(binstub),
    )
    assert prefix == [str(app_python), "-I", "-B", "-X", "utf8", "-m", "agent_worktrees"]

    # If the selected new-footprint slot is absent, fail closed (never fall back to legacy 1.44.1-dev1).
    (app_root / "current-version").unlink()
    with pytest.raises(RuntimeError, match="repos-gh-v1"):
        github_peer.resolve_strict_github_prefix(
            invocation=None, command_resolver=lambda: str(binstub),
        )

    # Malformed selector also fails closed.
    (app_root / "current-version").write_text("1.51.20-dev1\n", encoding="utf-8")
    (suite / "install-footprint").write_text("invalid-mode\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="repos-gh-v1"):
        github_peer.resolve_strict_github_prefix(
            invocation=None, command_resolver=lambda: str(binstub),
        )

