"""Tests for the ai-attribution session guidance writer."""

from __future__ import annotations

import importlib.util
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import time as time_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, cast

import pytest

_PLUGIN = Path(__file__).resolve().parents[1]
_SCRIPT = _PLUGIN / "scripts" / "write_session_guidance.py"
_SPEC = importlib.util.spec_from_file_location("ai_guidance_writer_under_test", _SCRIPT)
assert _SPEC and _SPEC.loader
writer = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = writer
_SPEC.loader.exec_module(writer)


def _target(home: Path) -> Path:
    return (
        home
        / ".copilot"
        / "session-state"
        / "session-1"
        / "instructions"
        / "ai-attribution"
        / "session-guidance.instructions.md"
    )


@pytest.fixture(autouse=True)
def _clear_copilot_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COPILOT_HOME", raising=False)


@pytest.mark.parametrize("entrypoint", ["python", "pwsh", "powershell.exe", "bash"])
def test_cold_writer_preserves_complete_payload(tmp_path: Path, entrypoint: str) -> None:
    from agent_procutil.owned_process import run_caller_owned

    if entrypoint == "bash" and os.name == "nt":
        pytest.skip("Native POSIX guidance wrapper required")
    shell = shutil.which(entrypoint) if entrypoint != "python" else None
    if entrypoint != "python" and not shell:
        pytest.skip("Native guidance shell unavailable")
    root = tmp_path / "payload"
    shutil.copytree(
        _PLUGIN / "scripts", root / "scripts",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    shutil.copy2(_PLUGIN / "plugin.json", root / "plugin.json")
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        **os.environ, "HOME": str(home), "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData"), "XDG_CONFIG_HOME": str(home / ".config"),
        "COPILOT_PLUGIN_ROOT": str(root),
        "PATH": str(Path(getattr(sys, "_base_executable", sys.executable)).parent) + os.pathsep + os.environ["PATH"],
    }
    for key in ("PYTHONDONTWRITEBYTECODE", "PYTHONPYCACHEPREFIX", "COPILOT_CUSTOM_INSTRUCTIONS_DIRS"):
        env.pop(key, None)
    initialized = run_caller_owned(
        ["git", "init", "-q", str(repo)], cwd=tmp_path, env=env, timeout=10,
        max_stdout_bytes=8192, max_stderr_bytes=8192,
    )
    assert initialized.returncode == 0, initialized.stderr
    if entrypoint == "python":
        argv = [sys.executable, "-I", str(root / "scripts" / "write_session_guidance.py")]
    elif entrypoint == "bash":
        assert shell is not None
        argv = [shell, str(root / "scripts" / "write-session-guidance.sh")]
    else:
        assert shell is not None
        argv = [shell, "-NoProfile", "-File", str(root / "scripts" / "write-session-guidance.ps1")]

    def entries() -> dict[str, bytes | None]:
        return {
            str(path.relative_to(root)): path.read_bytes() if path.is_file() else None
            for path in root.rglob("*")
        }

    before = entries()
    for _ in range(2):
        result = run_caller_owned(
            argv, cwd=repo, env=env, timeout=30,
            input_text=json.dumps({"sessionId": "session-1", "cwd": str(repo)}),
            max_stdout_bytes=8192, max_stderr_bytes=8192,
        )
        assert result.returncode == 0 and json.loads(result.stdout) == {}, result.stderr
        guidance = _target(home).read_text(encoding="utf-8")
        assert "attribution" in guidance.lower()
        assert "No current AI attribution guidance was available" not in guidance
        assert entries() == before


def test_writes_current_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        writer,
        "_run_contributor",
        lambda root, payload: "[owner: ai-attribution@1.0.0]\npolicy",
    )
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert _target(tmp_path).read_text(encoding="utf-8") == (
        "# AI attribution session guidance\n\n"
        "[owner: ai-attribution@1.0.0]\npolicy\n"
    )


def test_no_content_replaces_stale_guidance(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "")
    target = _target(tmp_path)
    target.parent.mkdir(parents=True)
    target.write_text("stale policy", encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    content = target.read_text(encoding="utf-8")
    assert "stale policy" not in content
    assert "unavailable" in content


def test_cache_miss_calls_contributor_then_hits_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[bytes] = []

    def fake_contributor(root: Path, payload: bytes) -> str:
        calls.append(payload)
        return "[owner: ai-attribution@1.0.0]\npolicy"

    monkeypatch.setattr(writer, "_run_contributor", fake_contributor)
    repo = tmp_path / "repo"
    repo.mkdir()
    payload = {"sessionId": "session-1", "cwd": str(repo)}

    assert writer.write_session_guidance(payload, home=tmp_path)
    assert len(calls) == 1
    assert "policy" in _target(tmp_path).read_text(encoding="utf-8")

    # A second session (different sessionId, same repo cwd) must hit the
    # cache rather than invoking the contributor again.
    payload2 = {"sessionId": "session-2", "cwd": str(repo)}
    assert writer.write_session_guidance(payload2, home=tmp_path)
    assert len(calls) == 1, "second call should have been served from cache"
    second_target = (
        tmp_path
        / ".copilot"
        / "session-state"
        / "session-2"
        / "instructions"
        / "ai-attribution"
        / "session-guidance.instructions.md"
    )
    assert "policy" in second_target.read_text(encoding="utf-8")


def test_cache_expired_recomputes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[int] = []
    monkeypatch.setattr(
        writer, "_run_contributor", lambda *args: cast(Callable[[int], object], calls.append)(1) or "fresh policy"
    )
    repo = tmp_path / "repo"
    repo.mkdir()
    cache_dir = writer._cache_dir(tmp_path)
    cache_dir.mkdir(parents=True)
    key = writer._repo_cache_key(str(repo))
    (cache_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "version": writer._CACHE_FORMAT_VERSION,
                "computed_at": 0.0,
                "guidance": "stale cached policy",
            }
        ),
        encoding="utf-8",
    )
    assert writer.write_session_guidance(
        {"sessionId": "session-1", "cwd": str(repo)}, home=tmp_path
    )
    assert len(calls) == 1
    assert "fresh policy" in _target(tmp_path).read_text(encoding="utf-8")


def test_force_refresh_env_bypasses_fresh_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[int] = []
    monkeypatch.setattr(
        writer, "_run_contributor", lambda *args: cast(Callable[[int], object], calls.append)(1) or "recomputed"
    )
    monkeypatch.setenv("AI_ATTRIBUTION_FORCE_REFRESH", "1")
    repo = tmp_path / "repo"
    repo.mkdir()
    cache_dir = writer._cache_dir(tmp_path)
    cache_dir.mkdir(parents=True)
    key = writer._repo_cache_key(str(repo))
    (cache_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "version": writer._CACHE_FORMAT_VERSION,
                "computed_at": time_module.time(),
                "guidance": "fresh cached policy",
            }
        ),
        encoding="utf-8",
    )
    assert writer.write_session_guidance(
        {"sessionId": "session-1", "cwd": str(repo)}, home=tmp_path
    )
    assert len(calls) == 1
    assert "recomputed" in _target(tmp_path).read_text(encoding="utf-8")


def test_missing_cwd_never_caches(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[int] = []
    monkeypatch.setattr(
        writer, "_run_contributor", lambda *args: cast(Callable[[int], object], calls.append)(1) or "policy"
    )
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert writer.write_session_guidance({"sessionId": "session-2"}, home=tmp_path)
    assert len(calls) == 2, "no cwd means no cache key, so every call recomputes"
    assert not writer._cache_dir(tmp_path).exists()


def test_root_lookup_is_reused_for_cache_and_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[str] = []
    monkeypatch.setattr(writer, "_repo_root", lambda cwd: cast(Callable[[str], object], calls.append)(cwd) or cwd)
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "")
    repo = tmp_path / "repo"
    repo.mkdir()
    payload = {"sessionId": "session-1", "cwd": str(repo)}
    assert writer.write_session_guidance(payload, home=tmp_path)
    assert calls == [str(repo)]
    calls.clear()
    assert writer.write_session_guidance(payload, home=tmp_path)
    assert calls == [str(repo)]


def test_writer_subprocesses_do_not_allocate_windows_consoles(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def run(*args: Any, **kwargs: Any) -> SimpleNamespace:
        calls.append(kwargs)
        output = b'{"additionalContext":"policy"}' if "input" in kwargs else "repo"
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr(writer.subprocess, "run", run)
    monkeypatch.setattr(writer, "_contributor_argv", lambda root: ["shell"])
    assert writer._repo_root("repo") == "repo"
    assert writer._run_contributor(Path("."), b"{}") == "policy"
    expected = getattr(subprocess, "CREATE_NO_WINDOW") if os.name == "nt" else 0
    assert [call["creationflags"] for call in calls] == [expected, expected]


_LEGACY_CONF_NOTICE = (
    "deprecated .github/ai-attribution.conf; "
    "move it to .copilot-extensions/ai-attribution/config.conf"
)
_CANONICAL_PROFILE = Path(".copilot-extensions") / "ai-attribution" / "config.json"
_LEGACY_PROFILE = Path(".github") / "ai-attribution.json"


def _isolate_profiles(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "config"))
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "")
    monkeypatch.delenv("AI_ATTRIBUTION_FORCE_REFRESH", raising=False)
    monkeypatch.setattr(sys.modules[writer.load_profile.__module__], "_REPORTED_NOTICES", set())


def _write_repo_profile(path: Path, header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "rules": [{"header": header}]}), encoding="utf-8")


def _cache_file(home: Path, repo: Path) -> Path:
    return cast(Path, writer._cache_dir(home)) / f"{writer._repo_cache_key(str(repo))}.json"


def test_only_allowlisted_producer_notices_are_forwarded() -> None:
    stderr = (
        f"[ai-attribution] {_LEGACY_CONF_NOTICE}\n"
        "[ai-attribution] could not safely read config\n"
        f"[ai-attribution] {_LEGACY_CONF_NOTICE}\n"
        f"{_LEGACY_CONF_NOTICE}\n"
    ).encode("utf-8")
    assert writer._forwarded_notices(stderr) == [_LEGACY_CONF_NOTICE]
    assert writer._forwarded_notices(None) == []


def test_version_three_cache_is_recomputed_after_upgrade(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A version-3 entry watched only the legacy profile, so it must not replay."""
    calls: list[int] = []
    monkeypatch.setattr(
        writer, "_run_contributor", lambda *args: cast(Callable[[int], object], calls.append)(1) or "current policy"
    )
    _isolate_profiles(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    _write_repo_profile(repo / _CANONICAL_PROFILE, "AI canonical")
    cache = _cache_file(tmp_path, repo)
    cache.parent.mkdir(parents=True)
    cache.write_text(json.dumps({
        "version": 3, "computed_at": time_module.time(), "guidance": "stale policy",
        "profile_guidance": "stale policy\n\nAI legacy", "profile_header": writer._GUIDANCE_HEADER,
        "profile_probes": [{"path": str(repo / _LEGACY_PROFILE), "sha256": None}],
    }), encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1", "cwd": str(repo)}, home=tmp_path)
    actual = _target(tmp_path).read_text(encoding="utf-8")
    assert calls == [1]
    assert "stale policy" not in actual and "AI legacy" not in actual
    assert "current policy" in actual and "AI canonical" in actual
    refreshed = json.loads(cache.read_text(encoding="utf-8"))
    assert refreshed["version"] == writer._CACHE_FORMAT_VERSION == 4
    assert "AI canonical" in refreshed["profile_guidance"]


def test_native_wrapper_never_replays_version_three_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        git = shutil.which("git")
        if not shell or not git:
            pytest.skip("native shell unavailable")
        native_path = os.pathsep.join((
            str(Path(git).parent), str(Path(shell).parent),
            str(Path(os.environ["SystemRoot"]) / "System32"),
        ))
        command = [shell, "-NoProfile", "-File", str(_PLUGIN / "scripts" / "write-session-guidance.ps1")]
    else:
        shell, jq, sha = _bash_prereqs()
        if not (shell and jq and sha):
            pytest.skip("native shell unavailable")
        tools = tmp_path / "native-tools"
        tools.mkdir()
        for name in ("git", "jq", "sha256sum", "shasum", "cat", "cut", "date",
                     "awk", "dirname", "wc", "mkdir", "mv", "rm"):
            executable = shutil.which(name)
            if executable:
                (tools / name).symlink_to(executable)
        native_path = str(tools)
        command = [shell, str(_PLUGIN / "scripts" / "write-session-guidance.sh")]
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    _isolate_profiles(monkeypatch, home)
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    _write_repo_profile(repo / _CANONICAL_PROFILE, "AI canonical")
    assert writer.write_session_guidance({"sessionId": "seed", "cwd": str(repo)}, home=home)
    cache = _cache_file(home, repo)
    seeded = json.loads(cache.read_text(encoding="utf-8"))
    seeded["profile_guidance"] = "stale legacy signature"
    env = {**os.environ, "PATH": native_path, "COPILOT_PLUGIN_ROOT": str(_PLUGIN)}
    results: dict[int, str | None] = {}
    for version in (4, 3):
        cache.write_text(json.dumps({**seeded, "version": version}), encoding="utf-8")
        session = f"version-{version}"
        result = subprocess.run(
            command, input=json.dumps({"sessionId": session, "cwd": str(repo)}),
            text=True, capture_output=True, env=env, check=True, timeout=60,
        )
        assert result.stdout == "{}"
        target = _target(home).parents[3] / session / "instructions" / "ai-attribution" / _target(home).name
        results[version] = target.read_text(encoding="utf-8") if target.exists() else None
    # Version 4 proves the fast path serves this cache; version 3 must fall
    # through to the Python writer, which is unavailable on this PATH.
    assert "stale legacy signature" in (results[4] or "")
    assert "stale legacy signature" not in (results[3] or "")


@pytest.mark.parametrize("shell_name", ["powershell", "bash"])
def test_legacy_repo_config_notice_reaches_session_guidance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
    shell_name: str,
) -> None:
    if shell_name == "bash":
        shell = shutil.which("bash") if os.name != "nt" else None
        argv = [str(shell), str(_PLUGIN / "scripts" / "emit-policy.sh")]
    else:
        shell = (shutil.which("pwsh") or shutil.which("powershell.exe")) if os.name == "nt" else shutil.which("pwsh")
        argv = [str(shell), "-NoLogo", "-NoProfile", "-File", str(_PLUGIN / "scripts" / "emit-policy.ps1")]
    if not shell:
        pytest.skip("native policy shell unavailable")
    monkeypatch.setattr(writer, "_contributor_argv", lambda root: argv)
    home = tmp_path / "home"
    home.mkdir()
    _isolate_profiles(monkeypatch, home)
    monkeypatch.setenv("APPDATA", str(home / "AppData"))
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    (repo / "docs").mkdir()
    (repo / "docs" / "CONTRIBUTING.md").write_text("# Contribution guide\n", encoding="utf-8")
    legacy = repo / ".github" / "ai-attribution.conf"
    legacy.parent.mkdir()
    legacy.write_text("contribution_guide=docs/CONTRIBUTING.md\n", encoding="utf-8")
    line = f"Configuration notice: {_LEGACY_CONF_NOTICE}."

    assert writer.write_session_guidance({"sessionId": "session-1", "cwd": str(repo)}, home=home)
    actual = _target(home).read_text(encoding="utf-8")
    assert "`docs/CONTRIBUTING.md`" in actual
    assert actual.count(line) == 1
    assert capsys.readouterr().err.splitlines().count(f"[ai-attribution] {_LEGACY_CONF_NOTICE}") == 1

    canonical = repo / ".copilot-extensions" / "ai-attribution" / "config.conf"
    canonical.parent.mkdir(parents=True)
    legacy.replace(canonical)
    monkeypatch.setenv("AI_ATTRIBUTION_FORCE_REFRESH", "1")
    assert writer.write_session_guidance({"sessionId": "session-2", "cwd": str(repo)}, home=home)
    moved = (_target(home).parents[3] / "session-2" / "instructions" / "ai-attribution"
             / _target(home).name).read_text(encoding="utf-8")
    assert "`docs/CONTRIBUTING.md`" in moved
    assert "Configuration notice" not in moved
    assert "deprecated" not in capsys.readouterr().err


def test_legacy_repo_profile_notice_is_delivered_and_cached(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    _isolate_profiles(monkeypatch, tmp_path)
    repo = tmp_path / "repo"
    repo.mkdir()
    legacy = repo / _LEGACY_PROFILE
    _write_repo_profile(legacy, "AI legacy")
    line = f"Configuration notice: {writer.LEGACY_REPO_PROFILE_NOTICE}."

    assert writer.write_session_guidance({"sessionId": "session-1", "cwd": str(repo)}, home=tmp_path)
    actual = _target(tmp_path).read_text(encoding="utf-8")
    assert "AI legacy" in actual and actual.count(line) == 1
    assert line in json.loads(_cache_file(tmp_path, repo).read_text(encoding="utf-8"))["profile_guidance"]
    assert capsys.readouterr().err.count("deprecated .github/ai-attribution.json") == 1

    legacy.unlink()
    _write_repo_profile(repo / _CANONICAL_PROFILE, "AI canonical")
    assert writer.write_session_guidance({"sessionId": "session-2", "cwd": str(repo)}, home=tmp_path)
    moved = (_target(tmp_path).parents[3] / "session-2" / "instructions" / "ai-attribution"
             / _target(tmp_path).name).read_text(encoding="utf-8")
    assert "AI canonical" in moved and "Configuration notice" not in moved


def test_over_budget_content_writes_explicit_status(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "x" * 5000)
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    assert "omitted because" in _target(tmp_path).read_text(encoding="utf-8")


@pytest.mark.parametrize("base_bytes", [3400, 4050])
@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_large_profile_never_displaces_policy_or_tightening(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_bytes: int,
) -> None:
    kernel = "Self-authored contributions may omit disclosure."
    base = kernel + "x" * (base_bytes - len(kernel))
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: base)
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    config = tmp_path / ".copilot" / "ai-attribution.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"version": 1, "rules": [
        {"header": "AI " * 150, "required": True},
    ]}),
                      encoding="utf-8")
    repo = tmp_path / "repo"
    repo.mkdir()
    assert writer.write_session_guidance(
        {"sessionId": "session-1", "cwd": str(repo)}, home=tmp_path
    )
    actual = _target(tmp_path).read_text(encoding="utf-8")
    assert base in actual
    assert actual.startswith("Disclose AI for ALL contributions.\n\n")
    assert len(actual.encode("utf-8")) <= 4096
    cache = json.loads(next(writer._cache_dir(tmp_path).glob("*.json")).read_text())
    assert cache["profile_header"] + cache["profile_guidance"] + "\n" == actual
    shell = (shutil.which("pwsh") or shutil.which("powershell.exe")) if os.name == "nt" else shutil.which("bash")
    if not shell:
        pytest.skip("native shell unavailable")
    if os.name == "nt":
        native_path = os.pathsep.join((
            str(Path(cast(str, shutil.which("git"))).parent), str(Path(shell).parent),
            str(Path(os.environ["SystemRoot"]) / "System32"),
        ))
        command = [shell, "-NoProfile", "-File", str(_PLUGIN / "scripts" / "write-session-guidance.ps1")]
    else:
        tools = tmp_path / "native-tools"
        tools.mkdir()
        for name in ("git", "jq", "sha256sum", "shasum", "cat", "cut", "date",
                     "awk", "dirname", "wc", "mkdir", "mv", "rm"):
            executable = shutil.which(name)
            if executable:
                (tools / name).symlink_to(executable)
        if not shutil.which("jq") or not (shutil.which("sha256sum") or shutil.which("shasum")):
            pytest.skip("native JSON/hash tools unavailable")
        native_path = str(tools)
        command = [shell, str(_PLUGIN / "scripts" / "write-session-guidance.sh")]
    env = {**os.environ, "PATH": native_path, "HOME": str(tmp_path),
           "USERPROFILE": str(tmp_path), "COPILOT_PLUGIN_ROOT": str(_PLUGIN)}
    env.pop("AI_ATTRIBUTION_FORCE_REFRESH", None)
    result = subprocess.run(
        command, input=json.dumps({"sessionId": "session-2", "cwd": str(repo)}),
        text=True, capture_output=True, env=env, check=True,
    )
    assert json.loads(result.stdout) == {}
    warm_target = _target(tmp_path).parents[3] / "session-2" / "instructions" / "ai-attribution" / _target(tmp_path).name
    assert warm_target.read_text(encoding="utf-8") == actual


@pytest.mark.parametrize("raw", [
    "invalid", '{"version":1,"rules":' + "[" * 10000 + "]" * 10000 + "}",
    json.dumps({"version": 1, "variables": {"assistant": "human-review"},
                "rules": [{"header": "{assistant}ed"}]}),
], ids=["invalid-json", "deep-json", "review-claim"])
def test_bad_profile_preserves_kernel_with_visible_diagnostic(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str,
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "")
    config = tmp_path / ".copilot" / "ai-attribution.json"
    config.parent.mkdir()
    config.write_text(raw, encoding="utf-8")
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    actual = _target(tmp_path).read_text(encoding="utf-8")
    assert "Required disclosure." in actual
    assert "rejected" in actual
    assert actual.startswith("Disclose AI for ALL contributions.\n\n")


@pytest.mark.parametrize("directories", [
    "~missing-attribution-user/instructions", ",".join(["x"] * 129),
], ids=["missing-user", "entry-limit"])
def test_discovery_errors_preserve_kernel(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, directories: str,
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", directories)
    assert writer.write_session_guidance({"sessionId": "session-1"}, home=tmp_path)
    actual = _target(tmp_path).read_text(encoding="utf-8")
    assert "Required disclosure." in actual
    assert "discovery rejected" in actual
    assert actual.startswith("Disclose AI for ALL contributions.\n\n")


@pytest.mark.parametrize("session_id", ("", "../escape", "slash/value", "a" * 129))
def test_rejects_unsafe_session_ids(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session_id: str,
) -> None:
    monkeypatch.setattr(
        writer,
        "_run_contributor",
        lambda *args: pytest.fail("must not run for an unsafe session id"),
    )
    assert not writer.write_session_guidance({"sessionId": session_id}, home=tmp_path)
    assert not (tmp_path / ".copilot").exists()


@pytest.mark.parametrize("component", (".copilot", "session-state", "session-1"))
def test_rejects_ancestor_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, component: str,
) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "policy")
    outside = tmp_path / "outside"
    outside.mkdir()
    if component == ".copilot":
        link = tmp_path / ".copilot"
    elif component == "session-state":
        copilot = tmp_path / ".copilot"
        copilot.mkdir()
        link = copilot / "session-state"
    else:
        state = tmp_path / ".copilot" / "session-state"
        state.mkdir(parents=True)
        link = state / "session-1"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable")
    assert not writer.write_session_guidance(
        {"sessionId": "session-1"}, home=tmp_path
    )


def test_resolve_runtime_error_fails_open(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "policy")
    original_resolve = Path.resolve

    def resolve(path: Path, *args: Any, **kwargs: Any) -> Path:
        if path.name == "session-state":
            raise RuntimeError("symlink loop")
        return original_resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve)
    assert not writer.write_session_guidance(
        {"sessionId": "session-1"}, home=tmp_path
    )


def test_reparse_detection_without_link_creation() -> None:
    path = SimpleNamespace(
        lstat=lambda: SimpleNamespace(
            st_mode=stat.S_IFDIR,
            st_file_attributes=getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400),
        )
    )
    assert writer._is_link_or_reparse(path)


def test_main_always_emits_empty_object(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO("not json"))
    assert writer.main() == 0
    assert capsys.readouterr().out == "{}"


def test_powershell_wrapper_writes_bounded_session_file(tmp_path: Path) -> None:
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "COPILOT_PLUGIN_ROOT": str(_PLUGIN),
    }
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(_PLUGIN / "scripts" / "write-session-guidance.ps1"),
        ],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert content.startswith("# AI attribution session guidance\n\n")
    assert "[owner: ai-attribution@" in content
    assert len(content.encode("utf-8")) <= writer._GUIDANCE_MAX_BYTES


def test_powershell_wrapper_serves_warm_cache_without_spawning_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Proves the wrapper's cache fast path actually skips python on a hit,
    by stripping every python interpreter from PATH before invoking it: if
    the fast path did not serve this from cache and instead fell through to
    the python fallback, there would be no python to run it, and the session
    file would show the "unavailable" fallback text instead of the cached
    guidance asserted below."""
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    git_exe = shutil.which("git")
    if not git_exe:
        pytest.skip("git is unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()

    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "")
    monkeypatch.setattr(
        writer, "_run_contributor",
        lambda *args: "[owner: ai-attribution@1.0.0]\ncached policy only",
    )
    assert writer.write_session_guidance({"sessionId": "seed", "cwd": str(repo)}, home=home)

    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    # Start from the real environment (pwsh itself needs plenty of it --
    # SystemRoot, TEMP, PSModulePath, etc.) and strip out only the
    # directories that would let it find a python interpreter.
    python_dirs = {
        str(Path(p).resolve().parent)
        for name in ("python3", "python", "py")
        for p in [shutil.which(name)]
        if p
    }
    filtered_path = os.pathsep.join(
        part
        for part in os.environ.get("PATH", "").split(os.pathsep)
        if part and str(Path(part).resolve()) not in python_dirs
    )
    env = {
        **os.environ,
        "PATH": filtered_path,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "COPILOT_PLUGIN_ROOT": str(_PLUGIN),
    }
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(_PLUGIN / "scripts" / "write-session-guidance.ps1"),
        ],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert "cached policy only" in content
    assert "unavailable" not in content


def test_powershell_wrapper_falls_back_on_cold_cache(tmp_path: Path) -> None:
    """No cache entry yet -> the wrapper must fall through to the unchanged
    python path rather than silently producing no guidance."""
    shell = shutil.which("pwsh") or shutil.which("powershell.exe")
    if not shell:
        pytest.skip("PowerShell is unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    env = {
        **os.environ,
        "HOME": str(home),
        "USERPROFILE": str(home),
        "COPILOT_PLUGIN_ROOT": str(_PLUGIN),
    }
    for name in ("PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"):
        env.pop(name, None)
    result = subprocess.run(
        [
            shell,
            "-NoProfile",
            "-File",
            str(_PLUGIN / "scripts" / "write-session-guidance.ps1"),
        ],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert "[owner: ai-attribution@" in content
    # Recomputing via python must also have warmed the cache for next time.
    assert (writer._cache_dir(home) / f"{writer._repo_cache_key(str(repo))}.json").is_file()


def _bash_prereqs() -> tuple[str | None, str | None, str | None]:
    bash = shutil.which("bash")
    jq = shutil.which("jq")
    sha = shutil.which("sha256sum") or shutil.which("shasum")
    return bash, jq, sha


def test_bash_wrapper_writes_bounded_session_file(tmp_path: Path) -> None:
    bash, jq, sha = _bash_prereqs()
    if not (bash and jq and sha):
        pytest.skip("bash/jq/sha256sum unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    env = {**os.environ, "HOME": str(home), "COPILOT_PLUGIN_ROOT": str(_PLUGIN)}
    result = subprocess.run(
        [bash, str(_PLUGIN / "scripts" / "write-session-guidance.sh")],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert content.startswith("# AI attribution session guidance\n\n")
    assert "[owner: ai-attribution@" in content
    assert len(content.encode("utf-8")) <= writer._GUIDANCE_MAX_BYTES


def test_bash_wrapper_serves_warm_cache_without_spawning_python(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """Same proof as the PowerShell equivalent, adapted for bash: build an
    isolated PATH containing symlinks only to the tools the fast path needs
    (bash, jq, sha256sum/shasum, git, coreutils) and deliberately excluding
    every python3/python/py -- if the fast path did not serve this from
    cache and fell through to python, there would be none to invoke."""
    bash, jq, sha = _bash_prereqs()
    if not (bash and jq and sha):
        pytest.skip("bash/jq/sha256sum unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()

    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(home))
    for variable in ("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", "XDG_CONFIG_HOME", "APPDATA"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(
        writer, "_run_contributor",
        lambda *args: "[owner: ai-attribution@1.0.0]\ncached policy only",
    )
    assert writer.write_session_guidance({"sessionId": "seed", "cwd": str(repo)}, home=home)

    isolated_bin = tmp_path / "isolated-bin"
    isolated_bin.mkdir()
    for tool in (
        "bash", "jq", "sha256sum", "shasum", "git", "mkdir", "cat", "printf",
        "awk", "date", "mv", "rm", "dirname", "cut", "sed", "grep",
    ):
        src = shutil.which(tool)
        if src:
            try:
                (isolated_bin / tool).symlink_to(src)
            except OSError:
                pytest.skip("symlinks are unavailable")

    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    env = {
        "PATH": str(isolated_bin),
        "HOME": str(home),
        "COPILOT_PLUGIN_ROOT": str(_PLUGIN),
    }
    result = subprocess.run(
        [str(isolated_bin / "bash"), str(_PLUGIN / "scripts" / "write-session-guidance.sh")],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert "cached policy only" in content
    assert "unavailable" not in content


@pytest.mark.portfolio_tier("T3")
@pytest.mark.effect("process")
@pytest.mark.effect("filesystem")
def test_bash_warm_missing_roster_uses_constant_parser_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    bash, jq, sha = _bash_prereqs()
    if os.name == "nt" or not (bash and jq and sha):
        pytest.skip("native POSIX bash/jq/hash tools unavailable")
    repo, home, tools = (tmp_path / name for name in ("repo", "home", "tools"))
    home.mkdir()
    tools.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(writer, "_run_contributor", lambda *args: "Required disclosure.")
    for tool in ("git", "sha256sum", "shasum", "cat", "cut", "date", "awk",
                 "wc", "mkdir", "mv", "rm"):
        source = shutil.which(tool)
        if source:
            (tools / tool).symlink_to(source)
    for tool in ("jq", "dirname"):
        source = shutil.which(tool)
        assert source
        wrapper = tools / tool
        wrapper.write_text(
            "#!/bin/sh\nprintf '" + tool + "\\n' >> \"$CALL_LOG\"\nexec "
            + shlex.quote(source) + " \"$@\"\n", encoding="utf-8"
        )
        wrapper.chmod(0o700)
    log = tmp_path / "calls"
    counts = []
    for size in (1, 128):
        directories = [tmp_path / f"missing-{i}" for i in range(size)]
        monkeypatch.setenv("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", os.pathsep.join(map(str, directories)))
        assert writer.write_session_guidance(
            {"sessionId": f"seed-{size}", "cwd": str(repo)}, home=home
        )
        log.write_text("", encoding="utf-8")
        env = {**os.environ, "PATH": str(tools), "CALL_LOG": str(log),
               "COPILOT_PLUGIN_ROOT": str(_PLUGIN)}
        env.pop("AI_ATTRIBUTION_FORCE_REFRESH", None)
        session = f"warm-{size}"
        result = subprocess.run(
            [bash, str(_PLUGIN / "scripts" / "write-session-guidance.sh")],
            input=json.dumps({"sessionId": session, "cwd": str(repo)}),
            text=True, capture_output=True, env=env, check=True, timeout=30,
        )
        assert result.stdout == "{}"
        target = home / ".copilot" / "session-state" / session / "instructions" / "ai-attribution" / "session-guidance.instructions.md"
        assert "Required disclosure." in target.read_text(encoding="utf-8")
        calls = log.read_text(encoding="utf-8").splitlines()
        assert "dirname" not in calls
        counts.append(calls.count("jq"))
    assert 0 < counts[0] == counts[1] <= 12


def test_bash_wrapper_falls_back_on_cold_cache(tmp_path: Path) -> None:
    bash, jq, sha = _bash_prereqs()
    if not (bash and jq and sha):
        pytest.skip("bash/jq/sha256sum unavailable")
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    home = tmp_path / "home"
    home.mkdir()
    payload = json.dumps(
        {"sessionId": "session-1", "cwd": str(repo), "source": "copilot-cli"}
    )
    env = {**os.environ, "HOME": str(home), "COPILOT_PLUGIN_ROOT": str(_PLUGIN)}
    result = subprocess.run(
        [bash, str(_PLUGIN / "scripts" / "write-session-guidance.sh")],
        cwd=repo,
        env=env,
        input=payload,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "{}"
    content = _target(home).read_text(encoding="utf-8")
    assert "[owner: ai-attribution@" in content
    assert (writer._cache_dir(home) / f"{writer._repo_cache_key(str(repo))}.json").is_file()
