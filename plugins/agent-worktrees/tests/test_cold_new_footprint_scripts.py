"""Cold new-footprint-only script resolution (no legacy ~/.agent-worktrees or migration record).

Covers hosts bootstrapped directly with ``~/.copilot-extensions/install-footprint``
set to ``new``, where neither ``~/.agent-worktrees`` nor
``~/.copilot-extensions/footprint-migration/selected.json`` exists.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_HOSTS = ["bash", "pwsh"]


def _posix(path: Path) -> str:
    value = path.as_posix()
    return "/" + value[0].lower() + value[2:] if os.name == "nt" else value


def _executable(host: str) -> str:
    executable = shutil.which(host)
    if host == "bash" and os.name == "nt":
        git = shutil.which("git")
        candidate = Path(git).parent.parent / "bin" / "bash.exe" if git else None
        executable = str(candidate) if candidate and candidate.is_file() else None
    if not executable:
        pytest.skip(f"{host} unavailable")
    return executable


def _path(host: str, text: str) -> Path | None:
    text = text.strip()
    if not text:
        return None
    if host == "bash" and os.name == "nt" and text.startswith("/"):
        text = f"{text[1].upper()}:{text[2:]}"
    return Path(text)


def _app(home: Path) -> Path:
    return home / ".copilot-extensions" / "apps" / "agent-worktrees"


def _create_slot(root: Path, version: str) -> Path:
    slot = root / "versions" / version
    venv_bin = slot / ".venv" / ("Scripts" if os.name == "nt" else "bin")
    venv_bin.mkdir(parents=True, exist_ok=True)
    (slot / ".install-complete.json").write_text(
        json.dumps({"version": version, "completed_at": "2026-12-22T00:00:00Z", "pid": 1}),
        encoding="utf-8",
    )
    py_name = "python.exe" if os.name == "nt" else "python"
    python = venv_bin / py_name
    python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.chmod(0o755)
    (root / "current-version").write_text(version + "\n", encoding="utf-8")
    return python


def _cold_new_home(tmp_path: Path, *, with_slot: bool = True) -> tuple[Path, Path | None]:
    home = tmp_path / "cold-new-home"
    (home / ".copilot-extensions").mkdir(parents=True)
    (home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="ascii")
    python = _create_slot(_app(home), "2.0.0") if with_slot else None
    assert not (home / ".agent-worktrees").exists()
    assert not (home / ".copilot-extensions" / "footprint-migration").exists()
    return home, python


_UNISOLATED = {
    "AGENT_RT_ROOT", "AGENT_WORKTREES_ROOT", "AGENT_RT_FOLLOW", "AGENT_RT_FENCE_WAIT",
    "COPILOT_FOOTPRINT_FENCE_OWNER", "COPILOT_EXTENSIONS_BOOT_TRACE",
    "COPILOT_EXTENSIONS_CONTEXT", "AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT",
    "AGENT_WORKTREES_NO_SELFPROVISION", "AGENT_WORKTREES_INTERNAL_REQUIRE_RUNTIME",
    "AGENT_HOME",
}


def _clean_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() not in _UNISOLATED}
    env["USERPROFILE"] = str(home)
    env["HOME"] = _posix(home)
    if extra:
        env.update(extra)
    return env


def _load_script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"_cold_new_{name}", _SCRIPTS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("host", _HOSTS)
def test_resolve_runtime_selects_app_root_on_cold_new_footprint(
    host: str, tmp_path: Path,
) -> None:
    executable = _executable(host)
    home, expected = _cold_new_home(tmp_path)
    assert expected is not None

    def run_resolve(extra: dict[str, str] | None = None) -> Path | None:
        env = _clean_env(home, extra)
        if host == "bash":
            cmd = f"set -eu; . '{_posix(_SCRIPTS / 'resolve-runtime.sh')}'; printf '%s' \"$AW_PY\""
            argv = [executable, "-c", cmd]
        else:
            resolver = str(_SCRIPTS / "resolve-runtime.ps1").replace("'", "''")
            argv = [
                executable, "-NoProfile", "-NonInteractive", "-Command",
                f". '{resolver}'; [Console]::Out.Write($AwPy)",
            ]
        res = subprocess.run(
            argv, capture_output=True, text=True, env=env, timeout=60, creationflags=_NO_WINDOW,
        )
        assert res.returncode == 0, res.stderr
        return _path(host, res.stdout)

    assert run_resolve() == expected
    assert not (home / ".agent-worktrees").exists()
    # AGENT_RT_FOLLOW=0 retains opt-out to the default legacy root.
    assert run_resolve({"AGENT_RT_FOLLOW": "0"}) is None
    # Malformed and multi-line selectors fail closed (do not resolve the app root).
    for bad in ("newer\n", "new\n\n", "new\nextra\n"):
        (home / ".copilot-extensions" / "install-footprint").write_text(bad, encoding="ascii")
        assert run_resolve() is None


def test_launch_command_sh_honors_cold_new_footprint(tmp_path: Path) -> None:
    bash = _executable("bash")
    # Syntax check for both modified POSIX scripts.
    for script in ("launch-command.sh", "resolve-runtime.sh", "invoke-payload-runtime.sh"):
        syntax = subprocess.run(
            [bash, "-n", _posix(_SCRIPTS / script)],
            capture_output=True, text=True, timeout=30, creationflags=_NO_WINDOW,
        )
        assert syntax.returncode == 0, f"{script}: {syntax.stderr}"

    home, _ = _cold_new_home(tmp_path, with_slot=False)
    app_bin = _app(home) / "bin"
    app_bin.mkdir(parents=True, exist_ok=True)
    marker = tmp_path / "called.txt"
    fake_py = tmp_path / "fake-python.sh"
    fake_py.write_text(
        f"#!/usr/bin/env bash\n"
        f"if [[ \"$*\" == *'get worktree-id'* ]]; then printf 'wt-cold\\n'; exit 0; fi\n"
        f"if [[ \"$*\" == *'activity-log'* ]]; then printf '%s\\n' \"$*\" >> '{_posix(marker)}'; exit 0; fi\n",
        encoding="utf-8",
    )
    fake_py.chmod(0o755)
    (app_bin / "resolve-runtime.sh").write_text(
        f"AW_PY='{_posix(fake_py)}'\n", encoding="utf-8",
    )
    # AGENT_RT_FOLLOW=0 must retain the legacy default and NOT invoke the app resolver.
    opt_out = subprocess.run(
        [bash, _posix(_SCRIPTS / "launch-command.sh"), "--", "printf", "opt-out"],
        capture_output=True, text=True,
        env=_clean_env(home, {"AGENT_RT_FOLLOW": "0"}), timeout=60, creationflags=_NO_WINDOW,
    )
    assert opt_out.returncode == 0, opt_out.stderr
    assert opt_out.stdout == "opt-out"
    time.sleep(0.3)
    assert not marker.exists()

    res = subprocess.run(
        [bash, _posix(_SCRIPTS / "launch-command.sh"), "--", "printf", "hello-cold"],
        capture_output=True, text=True, env=_clean_env(home), timeout=60, creationflags=_NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr
    assert res.stdout == "hello-cold"
    deadline = time.monotonic() + 5.0
    while not marker.is_file() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert marker.is_file() and "copilot_invocation_attempted" in marker.read_text(encoding="utf-8")
    assert not (home / ".agent-worktrees").exists()


def test_hook_facts_post_tool_root_honors_cold_new_footprint(tmp_path: Path) -> None:
    if os.name != "nt":
        pytest.skip("hook-facts.ps1 native post-tool reader is Windows-only")
    pwsh = _executable("pwsh")
    home, _ = _cold_new_home(tmp_path, with_slot=False)
    facts = str(_SCRIPTS / "hook-facts.ps1").replace("'", "''")
    res = subprocess.run(
        [
            pwsh, "-NoProfile", "-NonInteractive", "-Command",
            f". '{facts}'; [Console]::Out.Write((Get-PostToolRuntimeRoot))",
        ],
        capture_output=True, text=True, env=_clean_env(home), timeout=60, creationflags=_NO_WINDOW,
    )
    assert res.returncode == 0, res.stderr
    assert Path(res.stdout.strip()) == _app(home)
    assert not (home / ".agent-worktrees").exists()


def test_nudge_status_uses_app_and_repos_roots_on_cold_new_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _ = _cold_new_home(tmp_path, with_slot=False)
    # 1. Standard `<project>.worktrees/<id>` layout resolves in O(1) without iterdir.
    direct_checkout = tmp_path / "src" / "demo.worktrees" / "wt-direct-1"
    direct_checkout.mkdir(parents=True)
    direct_tracking = (
        home / ".copilot-extensions" / "repos" / "demo" / "worktrees" / "wt-direct-1.yaml"
    )
    direct_tracking.parent.mkdir(parents=True)
    direct_tracking.write_text(
        "status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8",
    )
    nudge = _load_script("nudge_status")
    real_iterdir = Path.iterdir
    repos_scans = 0

    def counting_iterdir(self: Path) -> Any:
        nonlocal repos_scans
        if self == home / ".copilot-extensions" / "repos":
            repos_scans += 1
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_iterdir)
    assert nudge._find_tracking_yaml(str(direct_checkout), home) == ("wt-direct-1", direct_tracking)
    assert repos_scans == 0

    # 2. Non-standard checkout layout scans once, caches by mtime, and reuses the cache.
    # Also seed an existing repo without a worktrees/ dir yet so we prove first-worktree
    # creation is discovered without needing repos_dir mtime to change.
    (home / ".copilot-extensions" / "repos" / "later-repo").mkdir(parents=True)
    checkout = tmp_path / "src" / "wt-cold-1"
    checkout.mkdir(parents=True)
    tracking = home / ".copilot-extensions" / "repos" / "demo" / "worktrees" / "wt-cold-1.yaml"
    tracking.write_text("status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8")

    assert nudge._find_tracking_yaml(str(checkout), home) == ("wt-cold-1", tracking)
    assert repos_scans == 1
    assert nudge._find_tracking_yaml(str(checkout), home) == ("wt-cold-1", tracking)
    assert repos_scans == 1
    # Existing repo gains its first worktrees/ dir after caching; still found with zero rescan.
    later_checkout = tmp_path / "src" / "wt-later-1"
    later_checkout.mkdir(parents=True)
    later_tracking = (
        home / ".copilot-extensions" / "repos" / "later-repo" / "worktrees" / "wt-later-1.yaml"
    )
    later_tracking.parent.mkdir(parents=True)
    later_tracking.write_text(
        "status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8",
    )
    assert nudge._find_tracking_yaml(str(later_checkout), home) == ("wt-later-1", later_tracking)
    assert repos_scans == 1
    # Nested non-standard worktree inside a standard `<project>.worktrees/<outer>`:
    # first warm the cache BEFORE creating the inner YAML (so outer is returned),
    # then create the inner YAML and verify the next lookup immediately invalidates
    # and selects the nearer inner worktree with zero full-repos rescans.
    nested_inner = direct_checkout / "wt-nested-inner"
    nested_inner.mkdir(parents=True)
    assert nudge._find_tracking_yaml(str(nested_inner), home) == ("wt-direct-1", direct_tracking)
    assert repos_scans == 1
    nested_tracking = (
        home / ".copilot-extensions" / "repos" / "later-repo" / "worktrees" / "wt-nested-inner.yaml"
    )
    nested_tracking.write_text(
        "status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8",
    )
    assert nudge._find_tracking_yaml(str(nested_inner), home) == ("wt-nested-inner", nested_tracking)
    assert repos_scans == 1
    # Subdirectories below a standard worktree root hit the in-memory inverted index
    # without probing every repository for intermediate directory names (a/b/c or x/y/z).
    sub_dir = direct_checkout / "a" / "b" / "c"
    sub_dir.mkdir(parents=True)
    other_sub = direct_checkout / "x" / "y" / "z"
    other_sub.mkdir(parents=True)
    real_is_file = Path.is_file
    repo_probes = 0

    def counting_is_file(self: Path) -> bool:
        nonlocal repo_probes
        if str(self).startswith(str(home / ".copilot-extensions" / "repos")):
            repo_probes += 1
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", counting_is_file)
    assert nudge._find_tracking_yaml(str(sub_dir), home) == ("wt-direct-1", direct_tracking)
    assert nudge._find_tracking_yaml(str(other_sub), home) == ("wt-direct-1", direct_tracking)
    # Only the resolved wt-direct-1.yaml is stat'd (no per-repo probes for a/b/c/x/y/z).
    assert repo_probes <= 4
    # Transient enumeration error on a project's worktrees/ dir must NOT be cached as empty:
    # once access recovers (even with unchanged directory mtime), the next lookup succeeds.
    flaky_wt_dir = home / ".copilot-extensions" / "repos" / "flaky-repo" / "worktrees"
    flaky_wt_dir.mkdir(parents=True)
    flaky_tracking = flaky_wt_dir / "wt-flaky-1.yaml"
    flaky_tracking.write_text(
        "status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8",
    )
    flaky_checkout = tmp_path / "src" / "wt-flaky-1"
    flaky_checkout.mkdir(parents=True)
    fail_flaky = True

    def flaky_iterdir(self: Path) -> Any:
        nonlocal repos_scans
        if self == home / ".copilot-extensions" / "repos":
            repos_scans += 1
        if fail_flaky and self == flaky_wt_dir:
            raise PermissionError("transient lock")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", flaky_iterdir)
    assert nudge._find_tracking_yaml(str(flaky_checkout), home) is None
    fail_flaky = False
    assert nudge._find_tracking_yaml(str(flaky_checkout), home) == ("wt-flaky-1", flaky_tracking)

    # Large index (>64 KiB if serialized as JSON) stays reusable in SQLite without rescanning.
    big_wt_dir = home / ".copilot-extensions" / "repos" / "big-repo" / "worktrees"
    big_wt_dir.mkdir(parents=True)
    for i in range(400):
        (big_wt_dir / f"wt-long-codename-record-entry-{i:04d}-abcdef0123456789.yaml").write_text(
            "status: active\n", encoding="utf-8",
        )
    big_target = big_wt_dir / "wt-long-codename-record-entry-0399-abcdef0123456789.yaml"
    big_sub = tmp_path / "src" / "wt-long-codename-record-entry-0399-abcdef0123456789" / "deep"
    big_sub.mkdir(parents=True)
    big_scans = 0

    def counting_big_iterdir(self: Path) -> Any:
        nonlocal big_scans
        if self == big_wt_dir:
            big_scans += 1
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", counting_big_iterdir)
    assert nudge._find_tracking_yaml(str(big_sub), home) == (
        "wt-long-codename-record-entry-0399-abcdef0123456789", big_target,
    )
    assert big_scans == 1
    assert nudge._find_tracking_yaml(str(big_sub), home) == (
        "wt-long-codename-record-entry-0399-abcdef0123456789", big_target,
    )
    assert big_scans == 1

    # Session-bound published locator (`~/.copilot/session-state/<sessionId>/worktree-binding.json`)
    # is shared across both nudge_status and bind_nudge in hook_client._fallback_post() with
    # zero repos_dir scans or worktree-index lookups.
    binding_dir = home / ".copilot" / "session-state" / "sess-cold-1"
    binding_dir.mkdir(parents=True)
    (binding_dir / "worktree-binding.json").write_text(
        json.dumps({
            "sessionId": "sess-cold-1",
            "worktreeId": "wt-direct-1",
            "hookFacts": {
                "version": 1,
                "projectRoot": str(home / ".copilot-extensions" / "repos" / "demo"),
                "workspace": str(direct_checkout),
            },
        }),
        encoding="utf-8",
    )
    hook_client = _load_script("hook_client")
    fallback_repo_scans = 0
    fallback_repo_probes = 0

    def zero_repo_iterdir(self: Path) -> Any:
        nonlocal fallback_repo_scans
        if str(self).startswith(str(home / ".copilot-extensions" / "repos")):
            fallback_repo_scans += 1
        return real_iterdir(self)

    def counting_fallback_is_file(self: Path) -> bool:
        nonlocal fallback_repo_probes
        if str(self).startswith(str(home / ".copilot-extensions" / "repos")):
            fallback_repo_probes += 1
        return real_is_file(self)

    monkeypatch.delenv("AGENT_WORKTREES_NUDGE", raising=False)
    monkeypatch.delenv("AGENT_HOME", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(Path, "iterdir", zero_repo_iterdir)
    monkeypatch.setattr(Path, "is_file", counting_fallback_is_file)
    result = hook_client._fallback_post({"cwd": str(sub_dir), "sessionId": "sess-cold-1"}, home)
    assert fallback_repo_scans == 0
    # Bound lookup checks only the published YAML once and shares the result across both nudges.
    assert fallback_repo_probes <= 2
    assert "bind-session" in str(result.get("additionalContext") or "")
    assert (_app(home) / "nudge-state" / "wt-direct-1.json").is_file()
    assert not (home / ".agent-worktrees").exists()

    # Two-home regression: binding lives under real `home`, while `AGENT_HOME` owns the
    # state suite. When the owning `AGENT_HOME` suite refuses writer leases, `_fallback_post`
    # must check fences against `AGENT_HOME` and write nothing there (including bind-nudge).
    agent_home = tmp_path / "agent-home"
    (agent_home / ".copilot-extensions").mkdir(parents=True)
    (agent_home / ".copilot-extensions" / "install-footprint").write_text("new\n", encoding="ascii")
    (agent_home / ".copilot-extensions" / "footprint-writers").write_text("", encoding="ascii")
    ah_checkout = tmp_path / "src" / "demo.worktrees" / "wt-ah-1"
    ah_checkout.mkdir(parents=True)
    ah_tracking = (
        agent_home / ".copilot-extensions" / "repos" / "demo" / "worktrees" / "wt-ah-1.yaml"
    )
    ah_tracking.parent.mkdir(parents=True)
    ah_tracking.write_text("status: active\nstatus_note_at: '2026-12-22T00:00:00Z'\n", encoding="utf-8")
    ah_binding_dir = home / ".copilot" / "session-state" / "sess-ah-1"
    ah_binding_dir.mkdir(parents=True)
    (ah_binding_dir / "worktree-binding.json").write_text(
        json.dumps({
            "sessionId": "sess-ah-1",
            "worktreeId": "wt-ah-1",
            "hookFacts": {
                "version": 1,
                "projectRoot": str(agent_home / ".copilot-extensions" / "repos" / "demo"),
                "workspace": str(ah_checkout),
            },
        }),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    ah_result = hook_client._fallback_post({"cwd": str(ah_checkout), "sessionId": "sess-ah-1"}, home)
    assert ah_result == {}
    assert not (ah_tracking.parent / "wt-ah-1.bind-nudge-at").exists()
    assert not (_app(agent_home) / "nudge-state").exists()


def test_invoke_payload_runtime_refuses_legacy_self_provision_on_cold_new_footprint(
    tmp_path: Path,
) -> None:
    if os.name != "nt":
        pytest.skip("Windows invoke-payload-runtime.ps1 test")
    pwsh = _executable("pwsh")
    home, _ = _cold_new_home(tmp_path, with_slot=False)
    payload_root = _SCRIPTS.parent
    env = _clean_env(home, {"AGENT_WORKTREES_PAYLOAD_ROOT": str(payload_root)})
    res = subprocess.run(
        [pwsh, "-NoProfile", "-File", str(_SCRIPTS / "invoke-payload-runtime.ps1"), "--version"],
        capture_output=True, text=True, env=env, timeout=60, creationflags=_NO_WINDOW,
    )
    assert res.returncode == 127, (res.stdout, res.stderr)
    assert "application-footprint runtime is not provisioned" in res.stderr
    assert not (home / ".agent-worktrees").exists()
