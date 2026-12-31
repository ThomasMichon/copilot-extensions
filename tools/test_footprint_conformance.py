"""Footprint conformance harness: isolation guard, selection and verdict logic (fakes, throwaway git repos)."""
from __future__ import annotations

from collections.abc import Callable, Iterator
import contextlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from typing import Any

import pytest

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import footprint_conformance as conformance  # noqa: E402
import footprint_conformance_guard as guard  # noqa: E402
import footprint_conformance_producer as producer  # noqa: E402
import footprint_conformance_roster as roster  # noqa: E402
from runtime_application_project import install_callbacks  # noqa: E402

SOURCES = {
    "worktree-manager": roster.Source("worktree-manager", "worktree-manager", "worktree-manager"),
    "agent-worktrees": roster.Source("agent-worktrees", "plugins/agent-worktrees", "agent-worktrees"),
    "agent-dispatch": roster.Source("agent-dispatch", "plugins/agent-dispatch", "agent-dispatch"),
    "agent-dispatch-service": roster.Source(
        "agent-dispatch-service", "services/dispatch", "dispatch-service",
    ),
}


def _guard(state: dict[str, dict[str, str]], failing: set[str]) -> guard.IsolationGuard:
    def provider(name: str) -> guard.Provider:
        def read() -> dict[str, str]:
            if name in failing:
                raise PermissionError("denied")
            return dict(state[name])
        return read

    profile = guard.RealProfile(home=Path("home"), daemon_registry=Path("registry"), environment={})
    return guard.IsolationGuard(profile, providers={name: provider(name) for name in state})


def test_isolation_guard_fails_untolerated_and_run_attributed_changes(tmp_path: Path) -> None:
    root = tmp_path / "run"
    state = {
        "local-bin": {"other-tool": "1:1"},
        "copilot-extensions": {"logs/session.log": "1:1"},
        "hkcu-run": {},
    }
    isolation = _guard(state, failing=set())
    isolation.start()
    state["local-bin"]["worktree-manager.ps1"] = "10:2"
    state["copilot-extensions"]["logs/session.log"] = "2:2"
    state["copilot-extensions"]["logs/escaped.log"] = "3:3"
    state["hkcu-run"]["Run\\agent"] = f"1:'{root / 'f' / 'daemon.exe'}'"
    escaped = {"copilot-extensions/logs/escaped.log": f"started under {root}"}

    result = isolation.finish(
        allow=["copilot-extensions/logs/*", "hkcu-run/*"], isolation_root=root,
        read_file=lambda change: [escaped.get(change.label, "")],
    )

    assert not result.ok
    assert sorted(change.label for change in result.violations) == [
        "copilot-extensions/logs/escaped.log", "hkcu-run/Run\\agent", "local-bin/worktree-manager.ps1",
    ]
    assert [change.label for change in result.tolerated] == ["copilot-extensions/logs/session.log"]


def test_os_noise_tolerates_only_unattributed_os_owned_tasks(tmp_path: Path) -> None:
    root = tmp_path / "run"
    os_task = guard.Change("scheduled-tasks", "\\Microsoft\\Windows\\Flighting\\OneSettings\\RefreshCache", "changed", "")
    named = guard.Change("scheduled-tasks", "\\Microsoft\\Windows\\Other", "changed", f"<Command>{root}</Command>")
    ours = guard.Change("scheduled-tasks", "\\worktree-manager", "added", "")

    result = guard.evaluate([os_task, named, ours], allow=conformance.OS_NOISE, isolation_root=root)

    assert result.tolerated == [os_task] and result.violations == [named, ours]


def test_isolation_guard_never_treats_an_unreadable_surface_as_clean(tmp_path: Path) -> None:
    isolation = _guard({"local-bin": {}, "scheduled-tasks": {}}, failing={"scheduled-tasks"})
    isolation.start()

    result = isolation.finish(allow=[], isolation_root=tmp_path)

    assert not result.violations
    assert not result.ok
    assert len(result.errors) == 2 and all(error.startswith("scheduled-tasks:") for error in result.errors)


@pytest.mark.parametrize(("paths", "expected"), [
    (["services/dispatch/src/agent_dispatch_service/app.py"], ["agent-dispatch-service"]),
    (["plugins/agent-dispatch/src/x.py", "plugins/agent-dispatch-extra/x.py"], ["agent-dispatch"]),
    ([r"plugins\agent-worktrees\hooks\x.py", "./apps/worktree-manager/runtime-source.json"],
     ["agent-worktrees", "worktree-manager"]),
    (["libs/agent-procutil/src/agent_procutil/owned_process.py"], ["worktree-manager"]),
    ([".github/workflows/footprint-conformance.yml"], ["worktree-manager"]),
    (["tools/application_footprint.py", "plugins/agent-worktrees/x.py"], ["agent-worktrees"]),
    (["services/dispatch/README.md", "plugins/agent-dispatch/tests/test_x.py", "docs/x.txt"], []),
    (["apps/unknown/runtime-source.json"], []),
])
def test_changed_paths_select_owning_apps_or_the_manager_for_shared_tooling(
    paths: list[str], expected: list[str],
) -> None:
    assert roster.changed_apps(paths, SOURCES) == expected


def test_matrix_selects_apps_per_runner_and_reports_truncated_apps() -> None:
    result = roster.matrix(["b", "a", "c", "a"], ["linux", "windows"], limit=2)

    assert result == {
        "apps": ["a", "b"], "systems": ["windows", "linux"],
        "shards": {"windows": ["a", "b"], "linux": ["a", "b"]}, "truncated": ["c"],
    }
    assert roster.matrix(["b", "a", "c"], ["linux"], limit=0)["truncated"] == []
    assert roster.matrix([], ["linux"])["systems"] == []


def test_full_roster_runs_on_a_few_warm_shards_covering_every_app_once() -> None:
    apps = [f"app-{index:02}" for index in range(21)]

    result = roster.matrix(apps, ["windows", "linux"])

    assert {system: len(groups) for system, groups in result["shards"].items()} == roster.SHARDS
    for groups in result["shards"].values():
        assert sorted(app for group in groups for app in group.split()) == apps


def test_select_writes_github_outputs_for_the_requested_roster(tmp_path: Path) -> None:
    output = tmp_path / "github-output"

    assert conformance.main([
        "select", "--app", "worktree-manager", "--os", "linux", "--github-output", str(output),
    ]) == 0

    lines = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert json.loads(lines["apps_json"]) == ["worktree-manager"]
    assert (lines["linux"], lines["windows"]) == ("true", "false")
    assert (json.loads(lines["linux_shards"]), json.loads(lines["windows_shards"])) == (["worktree-manager"], [])
    assert lines["apps"] == "worktree-manager" and lines["truncated"] == ""


def test_recorder_blocks_later_steps_but_always_runs_cleanup_and_guards() -> None:
    def fail() -> None:
        raise RuntimeError("boom")

    recorder = conformance.Recorder()
    recorder.run("stage", lambda: "ok")
    recorder.run("activate", fail)
    recorder.run("health", lambda: "unreached")
    recorder.run("stop", lambda: "stopped", always=True)

    assert [(step.name, step.status) for step in recorder.steps] == [
        ("stage", "passed"), ("activate", "failed"), ("health", "skipped"), ("stop", "passed"),
    ]
    assert recorder.steps[1].detail == "RuntimeError: boom"
    assert recorder.steps[2].detail == "blocked by activate"
    assert recorder.verdict == "failed"


def test_a_refused_step_makes_the_run_incomplete_never_passed() -> None:
    def refuse() -> None:
        raise conformance.StepRefused(conformance.NO_PRIVATE_ROUTING)

    def absent() -> None:
        raise conformance.NotApplicable("nothing to stop")

    recorder = conformance.Recorder()
    recorder.run("gate", refuse)
    recorder.run("activate", lambda: "unreached")
    recorder.run("stop", absent, always=True)

    assert [step.status for step in recorder.steps] == ["refused", "skipped", "not-applicable"]
    assert recorder.verdict == "incomplete"
    assert conformance.EXIT_CODES[recorder.verdict] == 2


_FEED_REFUSAL = f"{conformance.PRODUCE_PREREQUISITES}: {producer.NO_GOVERNED_FEED}"


@pytest.mark.parametrize(
    ("refused", "detail", "later_failure", "unsettled", "neutral"),
    [
        ("produce", _FEED_REFUSAL, False, 0, True),
        ("produce", f"{_FEED_REFUSAL} toolchain=governed ({'c' * 12} predates --toolchain-source)", False, 0, True),
        ("produce", f"{_FEED_REFUSAL} toolchain=governed (any reason)", False, 0, False),
        ("produce", f"{_FEED_REFUSAL}; work root or an ancestor is not privately owned", False, 0, False),
        ("produce", f"{conformance.PRODUCE_PREREQUISITES}: work root is not privately owned", False, 0, False),
        ("produce", _FEED_REFUSAL, True, 0, False),
        ("produce", _FEED_REFUSAL, False, 1, False),
        ("gate", conformance.NO_PRIVATE_ROUTING, False, 0, False),
    ],
)
def test_feed_gap_is_only_a_produce_refusal_naming_nothing_but_the_missing_feed(
    tmp_path: Path, refused: str, detail: str, later_failure: bool, unsettled: int, neutral: bool,
) -> None:
    def refuse() -> None:
        raise conformance.StepRefused(detail)

    def guard_fails() -> None:
        raise AssertionError("real profile changed")

    recorder = conformance.Recorder()
    recorder.run(refused, refuse)
    recorder.run("activate", lambda: "unreached")
    recorder.run("isolation-guard", guard_fails if later_failure else (lambda: "unchanged"), always=True)
    receipt = tmp_path / "receipt.json"
    receipt.write_text(json.dumps({
        "steps": [vars(step) for step in recorder.steps], "verdict": recorder.verdict,
        "unsettled_native_cleanup": unsettled,
    }), encoding="utf-8")

    assert conformance.main(["feed-gap", "--receipt", str(receipt)]) == (0 if neutral else 1)


class _CustodyError(RuntimeError):
    """Shape of ``agent_procutil.OwnedCleanupError``: unsettled custody with a bounded retry."""

    def __init__(self, *outcomes: BaseException | None) -> None:
        super().__init__("native child cleanup did not complete")
        self.outcomes = list(outcomes)

    def retry_cleanup(self, *, deadline: float) -> None:
        outcome = self.outcomes.pop(0)
        if outcome is not None:
            raise outcome


def test_failures_holding_native_cleanup_custody_are_retained_until_teardown_settles_them() -> None:
    settles, stuck = _CustodyError(None), _CustodyError(TimeoutError("child still running"))

    def translated() -> None:
        try:
            raise settles
        except RuntimeError as error:
            raise ValueError("activation failed") from error

    def direct() -> None:
        raise stuck

    recorder = conformance.Recorder()
    recorder.run("activate", translated)
    recorder.run("stop", direct, always=True)
    assert recorder.retained == [settles, stuck]
    assert "retained" in recorder.steps[0].detail

    with pytest.raises(AssertionError, match="1 of 2 retained native cleanup"):
        conformance.Conformance.native_cleanup(SimpleNamespace(recorder=recorder))  # type: ignore[arg-type]
    assert recorder.retained == [stuck]  # unsettled custody stays retained, never dropped
    with pytest.raises(conformance.NotApplicable):
        conformance.Conformance.native_cleanup(SimpleNamespace(recorder=conformance.Recorder()))  # type: ignore[arg-type]


def test_real_owned_cleanup_errors_are_retained_and_retried_with_a_future_deadline() -> None:
    conformance.bootstrap_paths()
    owned = pytest.importorskip("agent_procutil.owned_process")
    deadlines: list[float] = []
    error = owned.OwnedCleanupError(None, cleanup_retry=deadlines.append)

    def fail() -> None:
        raise error

    recorder = conformance.Recorder()
    recorder.run("health", fail)

    assert recorder.retained == [error]
    assert conformance.settle_retained(recorder.retained, seconds=30) == []
    assert recorder.retained == [] and len(deadlines) == 1


def test_lifecycle_teardown_outlasts_work_that_exhausts_the_run_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    conformance.bootstrap_paths()
    instances = pytest.importorskip("agent_procutil.daemon_instances")
    clock = [1000.0]
    monkeypatch.setattr(conformance, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=lambda _s: None))

    @contextlib.contextmanager
    def lifecycle(*, owner: str, registry_root: Path, deadline: float,
                  cleanup_results: list[Any]) -> Iterator[dict[str, str]]:
        yield {}
        # Like the real teardown: once its own deadline passes, no owner removal or record expiry.
        if clock[0] >= deadline:
            raise TimeoutError("original daemon lifecycle deadline exhausted")
        cleanup_results.append(SimpleNamespace(status="settled"))

    monkeypatch.setattr(instances, "daemon_test_lifecycle", lifecycle)
    contained = "COPILOT_EXTENSIONS_TEST_CONTAINED"
    if contained in os.environ:
        monkeypatch.setenv(contained, os.environ[contained])
    args = conformance.parser().parse_args(
        ["run", "--app", "agent-logger", "--work-root", str(tmp_path), "--timeout", "600"])
    run = conformance.Conformance(args)
    monkeypatch.setattr(run, "_install", lambda *, stage: None)
    run.activate()

    clock[0] = run.deadline  # installation and probes consumed all of ordinary work's time
    with pytest.raises(TimeoutError):
        run._remaining()
    assert run.stop().startswith("lease released")
    assert run.settled() == "1 cleanup receipt(s) settled"


def _task_export(enabled: str = "true", trigger: str = "<LogonTrigger />") -> str:
    def task(on: str, when: str) -> str:
        return (
            '  <Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\r\n'
            f"    <Settings>\r\n      <Enabled>{on}</Enabled>\r\n    </Settings>\r\n"
            f"    <Triggers>\r\n      {when}\r\n    </Triggers>\r\n"
            "    <Actions><Exec><Command>tool.exe</Command><Arguments>--sync</Arguments></Exec></Actions>\r\n"
            "  </Task>\r\n\r\n"
        )

    return (
        '<?xml version="1.0" encoding="UTF-16"?>\r\n<Tasks>\r\n'
        "  <!-- \\Vendor\\Updater -->\r\n" + task("true", "<LogonTrigger />")
        + "  <!-- \\Agent Runner -->\r\n" + task(enabled, trigger) + "</Tasks>\r\n"
    )


def test_scheduled_task_definitions_detect_disabled_and_retriggered_tasks() -> None:
    before = guard.task_definitions(_task_export())
    assert sorted(before) == ["\\Agent Runner", "\\Vendor\\Updater"]
    assert guard.task_definitions(_task_export()) == before

    for after in (_task_export(enabled="false"), _task_export(trigger="<BootTrigger />")):
        changes = guard.diff({"scheduled-tasks": before}, {"scheduled-tasks": guard.task_definitions(after)})
        assert [(change.label, change.kind) for change in changes] == [("scheduled-tasks/\\Agent Runner", "changed")]
    with pytest.raises(RuntimeError, match="without recognizable task headers"):
        guard.task_definitions('<Tasks><Task version="1.2"></Task></Tasks>')


def test_an_xml_escaped_run_path_in_a_servicing_task_is_still_attributed(tmp_path: Path) -> None:
    root = tmp_path / "A & B's" / "run"
    escaped = str(root).replace("&", "&amp;").replace("'", "&apos;")
    change = guard.Change("scheduled-tasks", "\\Microsoft\\Windows\\Escaped", "added", f"<Command>{escaped}\\x</Command>")

    result = guard.evaluate([change], allow=conformance.OS_NOISE, isolation_root=root)

    assert result.violations == [change] and not result.tolerated


def test_the_added_directory_listing_reads_a_bounded_number_of_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    big = tmp_path / "big"
    big.mkdir()
    for index in range(50):
        (big / f"f{index:02}").write_text("", encoding="utf-8")
    consumed = []
    real_scandir = os.scandir

    class Counting:
        def __init__(self, path: Path) -> None:
            self.inner = real_scandir(path)

        def __enter__(self) -> Counting:
            return self

        def __exit__(self, *exc: object) -> None:
            self.inner.close()

        def __iter__(self) -> Counting:
            return self

        def __next__(self) -> os.DirEntry[str]:
            entry = next(self.inner)
            consumed.append(entry.name)
            return entry

    monkeypatch.setattr(os, "scandir", Counting)

    assert len(guard.directory_sample(big, limit=5)) == 5
    assert len(consumed) == 5


def test_a_directory_added_to_the_real_home_is_reported_with_what_it_holds(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    profile = guard.RealProfile(home=home, daemon_registry=tmp_path / "registry", environment={})
    isolation = guard.IsolationGuard(profile, providers={"home": profile.providers()["home"]})
    isolation.start()
    (home / ".local" / "share" / "tool").mkdir(parents=True)
    (home / ".local" / "share" / "tool" / "state.db").write_text("x", encoding="utf-8")

    result = isolation.finish(allow=[], isolation_root=tmp_path / "run")

    assert [change.label for change in result.violations] == ["home/.local"]
    assert result.as_dict()["contents"] == {"home/.local": ["share/", "share/tool/", "share/tool/state.db"]}


def test_global_git_config_writes_to_the_real_profile_are_detected(tmp_path: Path) -> None:
    home, config, inherited = tmp_path / "home", tmp_path / "xdg", tmp_path / "inherited.gitconfig"
    home.mkdir()
    (home / ".gitconfig").write_text("[user]\n", encoding="utf-8")
    profile = guard.RealProfile(
        home=home, daemon_registry=tmp_path / "registry",
        environment={"XDG_CONFIG_HOME": str(config), "GIT_CONFIG_GLOBAL": str(inherited)},
    )
    isolation = guard.IsolationGuard(profile, providers={"git-config": profile.providers()["git-config"]})
    isolation.start()
    (home / ".gitconfig").write_text("[user]\n[core]\n\tlongpaths = true\n", encoding="utf-8")
    (config / "git").mkdir(parents=True)
    (config / "git" / "config").write_text("[core]\n", encoding="utf-8")
    inherited.write_text("[core]\n\tlongpaths = true\n", encoding="utf-8")

    result = isolation.finish(allow=[], isolation_root=tmp_path / "run")

    assert [(change.label, change.kind) for change in result.violations] == [
        ("git-config/.gitconfig", "changed"), ("git-config/GIT_CONFIG_GLOBAL", "added"),
        ("git-config/git/config", "added"),
    ]
    discarded = guard.RealProfile(home=home, daemon_registry=tmp_path / "registry", environment={
        "XDG_CONFIG_HOME": str(config), "GIT_CONFIG_GLOBAL": os.devnull,
    })
    assert "GIT_CONFIG_GLOBAL" not in discarded.providers()["git-config"]()


def test_the_fixture_routes_global_git_writes_and_repository_selectors_away_from_the_caller(
    tmp_path: Path,
) -> None:
    conformance.bootstrap_paths()
    real = tmp_path / "real.gitconfig"
    real.write_text("[user]\n", encoding="utf-8")
    inherited = {
        **os.environ, "GIT_CONFIG_GLOBAL": str(real), "GIT_DIR": str(tmp_path / "caller.git"),
        "GIT_WORK_TREE": str(tmp_path / "caller"),
    }

    env = conformance.fixture_environment(inherited, tmp_path / "fixture", selected=["worktree-manager"])
    subprocess.run(
        ["git", "config", "--global", "core.longpaths", "true"], env=env, check=True, capture_output=True,
        cwd=tmp_path, creationflags=guard.NO_WINDOW,
    )

    assert real.read_text(encoding="utf-8") == "[user]\n"
    assert Path(env["GIT_CONFIG_GLOBAL"]).is_relative_to(tmp_path / "fixture")
    assert "longpaths = true" in Path(env["GIT_CONFIG_GLOBAL"]).read_text(encoding="utf-8")
    assert not {"GIT_DIR", "GIT_WORK_TREE"} & {name.upper() for name in env}


def test_only_a_disposable_host_binds_its_user_manager_for_resident_scopes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import plugin_test_lifecycle

    def no_bus(env: dict[str, str]) -> dict[str, str]:
        raise ValueError("Native application testing requires an existing user-manager bus.")

    monkeypatch.setattr(plugin_test_lifecycle, "_native_scope_environment", no_bus)
    env = {"XDG_RUNTIME_DIR": str(tmp_path / "run")}

    assert conformance.native_scope_route(env, tmp_path, disposable=False) is env
    with pytest.raises(ValueError, match="Start this disposable host's user manager"):
        conformance.native_scope_route(env, tmp_path, disposable=True)


def test_git_and_the_producer_ignore_inherited_repository_selectors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conformance.bootstrap_paths()
    tree, work = tmp_path / "tree", tmp_path / "work"
    tree.mkdir()
    identity = ["-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", "-c", "commit.gpgsign=false"]
    for argv in (["init", "--quiet"], [*identity, "commit", "--quiet", "--allow-empty", "-m", "seed"]):
        subprocess.run(["git", "-C", str(tree), *argv], check=True, capture_output=True)
    commit = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    stray = tmp_path / "stray"
    monkeypatch.setenv("GIT_DIR", str(stray / "missing.git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(stray))
    monkeypatch.setenv("GIT_INDEX_FILE", str(stray / "index"))
    monkeypatch.setenv("GIT_CONFIG_COUNT", "0")

    clone = producer.checkout(tree, work, producer.Seeds(commit, commit, commit, commit, False))

    assert producer.git(clone, "rev-parse", "HEAD") == commit
    assert not stray.exists()
    env = producer.producer_environment(
        {key: value for key, value in os.environ.items() if key.upper() != "UV_CREDENTIALS_DIR"},
        work, cold_cache=True, cwd=clone, run_metadata=_fake_uv(monkeypatch, tmp_path)[0],
    )
    assert not {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"} & {name.upper() for name in env}
    assert env["GIT_CONFIG_COUNT"] == "0" and Path(env["TEMP"]) == work / "tmp"


def _fake_uv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> tuple[Callable[..., subprocess.CompletedProcess[bytes]], list[tuple[str, str | None]]]:
    """uv metadata answering ``auth dir``/``cache dir`` and recording the state root each call saw."""
    conformance.bootstrap_paths()
    dependencies = pytest.importorskip("installer_dependency_policy")
    monkeypatch.setattr(dependencies, "_select_uv_executable", lambda uv: uv)
    answers = {"auth": tmp_path / "roaming" / "uv" / "credentials", "cache": tmp_path / "local" / "uv" / "cache"}
    calls: list[tuple[str, str | None]] = []

    def run(argv: list[str], **options: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((argv[1], options["env"].get("LOCALAPPDATA")))
        return subprocess.CompletedProcess(argv, 0, f"{answers[argv[1]]}\n".encode(), b"")

    return run, calls


def test_the_producer_keeps_feed_auth_and_cache_but_moves_its_state_out_of_the_real_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_metadata, calls = _fake_uv(monkeypatch, tmp_path)
    home, real_local, real_state, work = (tmp_path / name for name in ("home", "local", "state", "work"))
    environ = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {"UV_CACHE_DIR", "UV_CREDENTIALS_DIR", "NETRC"}
    }
    environ.update({
        "HOME": str(home), "USERPROFILE": str(home), "LOCALAPPDATA": str(real_local),
        "XDG_STATE_HOME": str(real_state), "UV_DEFAULT_INDEX": "https://feed.example.invalid/simple",
    })

    env = producer.producer_environment(environ, work, cold_cache=False, cwd=tmp_path, run_metadata=run_metadata)

    assert calls == [("auth", str(real_local)), ("cache", str(real_local))]  # captured before the move
    assert env["UV_CREDENTIALS_DIR"] == str((tmp_path / "roaming" / "uv" / "credentials").resolve())
    assert env["NETRC"] == str((home / ".netrc").resolve())
    assert env["UV_CACHE_DIR"] == str(tmp_path / "local" / "uv" / "cache")
    assert env["UV_DEFAULT_INDEX"] == environ["UV_DEFAULT_INDEX"] and env["HOME"] == str(home)
    import governed_feed_trust

    for name in ("LOCALAPPDATA", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, env[name])
    assert governed_feed_trust._provenance_key_dir().is_relative_to(work)
    cold = producer.producer_environment(environ, work, cold_cache=True, cwd=tmp_path, run_metadata=run_metadata)
    assert cold["UV_CACHE_DIR"] == str(work / "uv-cache") and [call[0] for call in calls[2:]] == ["auth"]

    profile = guard.RealProfile(home=home, daemon_registry=tmp_path / "registry", environment=environ)
    isolation = guard.IsolationGuard(profile, providers={"producer-state": profile.providers()["producer-state"]})
    isolation.start()
    key = profile.state_root / "copilot-extensions" / "build-python-artifacts" / "provenance-key"
    key.parent.mkdir(parents=True)
    key.write_bytes(b"k" * 32)
    result = isolation.finish(allow=[], isolation_root=work)
    assert [change.label for change in result.violations] == ["producer-state/provenance-key"]


def test_the_public_toolchain_never_reads_or_locks_the_real_uv_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_metadata, calls = _fake_uv(monkeypatch, tmp_path)
    work = tmp_path / "work"
    environ = {key: value for key, value in os.environ.items() if key.upper() != "UV_CREDENTIALS_DIR"}

    env = producer.producer_environment(
        environ, work, cold_cache=True, cwd=tmp_path, run_metadata=run_metadata,
        toolchain_source="seasoned-public",
    )

    assert calls == []
    assert Path(env["UV_CREDENTIALS_DIR"]).is_dir() and Path(env["UV_CREDENTIALS_DIR"]).is_relative_to(work)


class _RegistryError(OSError):
    def __init__(self, code: int) -> None:
        super().__init__(f"registry error {code}")
        self.winerror = code


def test_registry_enumeration_stops_only_at_its_end_and_never_passes_a_partial_read() -> None:
    def registry(failure: int) -> SimpleNamespace:
        class Key:
            def __enter__(self) -> Key:
                return self

            def __exit__(self, *_: object) -> None:
                return None

        def enum_value(key: Key, index: int) -> tuple[str, str, int]:
            if index == 0:
                return ("Agent", "agent.exe", 1)
            raise _RegistryError(failure)

        return SimpleNamespace(
            HKEY_CURRENT_USER=0, KEY_READ=0, OpenKey=lambda *args: Key(), EnumValue=enum_value,
        )

    assert guard.registry_values(["Run"], registry=registry(259)) == {"Run\\Agent": "1:'agent.exe'"}
    with pytest.raises(_RegistryError):
        guard.registry_values(["Run"], registry=registry(5))


def test_an_unreadable_changed_file_fails_the_guard_but_a_vanished_one_is_tolerated(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / ".copilot-extensions" / "logs" / "unreadable").mkdir(parents=True)
    read = guard.file_reader(guard.RealProfile(home=home, daemon_registry=tmp_path / "registry", environment={}))
    unreadable = guard.Change("copilot-extensions", "logs/unreadable", "changed")
    vanished = guard.Change("copilot-extensions", "logs/rotated.log", "added")

    result = guard.evaluate(
        [unreadable, vanished], allow=["copilot-extensions/logs/*"], isolation_root=tmp_path / "run",
        read_file=read,
    )

    assert not result.ok and result.violations == [unreadable] and result.tolerated == [vanished]
    assert len(result.errors) == 1 and result.errors[0].startswith("copilot-extensions/logs/unreadable:")


def test_attribution_scans_the_complete_file_across_chunk_boundaries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, run = tmp_path / "home", tmp_path / "run"
    logs = home / ".copilot-extensions" / "logs"
    logs.mkdir(parents=True)
    filler = b"x" * (5 << 20)
    (logs / "late.log").write_bytes(filler + f"\nstarted under {run}\n".encode())
    (logs / "other.log").write_bytes(filler + b"\nunrelated\n")
    (logs / "split.log").write_text(f"\u00e9 started under {run} \u00e9", encoding="utf-8")
    read = guard.file_reader(guard.RealProfile(home=home, daemon_registry=tmp_path / "registry", environment={}))
    late, other, split = (guard.Change("copilot-extensions", f"logs/{name}.log", "changed") for name in (
        "late", "other", "split",
    ))

    def judge(*changes: guard.Change) -> guard.GuardResult:
        return guard.evaluate(
            list(changes), allow=["copilot-extensions/logs/*"], isolation_root=run, read_file=read,
        )

    result = judge(late, other)
    assert result.violations == [late] and result.tolerated == [other] and not result.errors
    monkeypatch.setattr(guard, "_CHUNK_BYTES", 5)
    assert judge(split).violations == [split]


def test_attribution_that_cannot_read_a_file_completely_fails_the_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, registry, run = tmp_path / "home", tmp_path / "registry", tmp_path / "run"
    (home / ".copilot-extensions" / "logs").mkdir(parents=True)
    (home / ".copilot-extensions" / "logs" / "flaky.log").write_bytes(b"x" * 64)
    registry.mkdir()
    (registry / "large.instance").write_bytes(b"x" * 64)
    read = guard.file_reader(guard.RealProfile(home=home, daemon_registry=registry, environment={}))
    flaky = guard.Change("copilot-extensions", "logs/flaky.log", "changed")
    large = guard.Change("daemon-registry", "large.instance", "added")

    class FailingHandle:
        def __init__(self) -> None:
            self.reads = 0

        def __enter__(self) -> FailingHandle:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self, size: int) -> bytes:
            self.reads += 1
            if self.reads > 1:
                raise OSError("device error")
            return b"x" * 4

    monkeypatch.setattr(guard, "_CHUNK_BYTES", 4)
    monkeypatch.setattr(guard, "_RECORD_LIMIT", 16)
    oversized = guard.evaluate([large], allow=["daemon-registry/*"], isolation_root=run, read_file=read)
    monkeypatch.setattr(guard, "open", lambda *_: FailingHandle(), raising=False)
    interrupted = guard.evaluate([flaky], allow=["copilot-extensions/logs/*"], isolation_root=run, read_file=read)

    for result, change in ((oversized, large), (interrupted, flaky)):
        assert result.violations == [change] and not result.tolerated
        assert len(result.errors) == 1 and result.errors[0].startswith(f"{change.label}:")


def test_daemon_instance_records_are_attributed_by_their_decoded_fields(tmp_path: Path) -> None:
    conformance.bootstrap_paths()
    records = pytest.importorskip("agent_procutil._daemon_instance_io")
    registry, run = tmp_path / "registry", tmp_path / "run"
    registry.mkdir()

    def write(instance: str, runtime_root: Path) -> guard.Change:
        records.write_record(
            registry / f"{instance}.instance",
            {"schema": "2", "instance_id": instance, "runtime_root": str(runtime_root)},
            plain=os.lstat, maximum=65536,
            open_private=lambda path, flags, mode: os.open(path, flags | getattr(os, "O_BINARY", 0), mode),
        )
        return guard.Change("daemon-registry", f"{instance}.instance", "added")

    escaped, unrelated = write("escaped", run / "f" / "runtime"), write("other", tmp_path / "elsewhere")
    raw = (registry / "escaped.instance").read_text(encoding="utf-8")
    assert not any(needle in raw.casefold() for needle in guard.root_needles(run))  # only encoded on disk

    result = guard.evaluate(
        [escaped, unrelated], allow=["daemon-registry/*"], isolation_root=run,
        read_file=guard.file_reader(guard.RealProfile(home=tmp_path / "home", daemon_registry=registry, environment={})),
    )

    assert result.violations == [escaped] and result.tolerated == [unrelated] and result.ok is False


def test_the_watched_daemon_registry_is_the_os_users_despite_redirected_profile_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    conformance.bootstrap_paths()
    store = pytest.importorskip("agent_procutil._daemon_instance_store")
    monkeypatch.delenv(store.REGISTRY_ENV, raising=False)
    for name in ("HOME", "LOCALAPPDATA", "XDG_STATE_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.setenv(name, str(tmp_path / name))

    registry = guard.RealProfile.detect().daemon_registry

    assert registry == store.registry_root()  # the location the owner actually writes
    assert not registry.is_relative_to(tmp_path)


def test_user_startup_surfaces_follow_the_active_xdg_config_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, xdg, run = tmp_path / "home", tmp_path / "xdg", tmp_path / "run"
    (home / ".config" / "autostart").mkdir(parents=True)
    profile = guard.RealProfile(
        home=home, daemon_registry=tmp_path / "registry", environment={"XDG_CONFIG_HOME": str(xdg)},
    )
    monkeypatch.setattr(sys, "platform", "linux")
    providers = profile.providers()
    before = {name: providers[name]() for name in ("systemd-user", "autostart")}
    for relative in ("systemd/user/agent.service", "autostart/agent.desktop"):
        (xdg / relative).parent.mkdir(parents=True, exist_ok=True)
        (xdg / relative).write_text(f"Exec={run / 'f' / 'agent'}\n", encoding="utf-8")

    assert before == {"systemd-user": {}, "autostart": {}}
    assert list(providers["systemd-user"]()) == ["agent.service"]
    assert list(providers["autostart"]()) == ["agent.desktop"]
    entry = guard.Change("autostart", "agent.desktop", "added")
    result = guard.evaluate(
        [entry], allow=["autostart/*"], isolation_root=run, read_file=guard.file_reader(profile),
    )
    assert result.violations == [entry] and not result.errors


@pytest.mark.parametrize(("name", "declaration", "kind"), [
    ("worktree-manager", {"setup": [], "start": []}, "private"),
    ("agent-logger", {"setup": [], "start": []}, "command-only"),
    ("agent-ssh-service", {"setup": [], "start": ["serve"]}, "unrouted"),
    ("agent-vault", {"setup": ["prepare"], "start": []}, "unrouted"),
])
def test_classify_requires_proved_routing_for_lifecycle(
    name: str, declaration: dict[str, list[str]], kind: str,
) -> None:
    assert conformance.classify(name, declaration) == kind


def test_health_accepts_a_configuration_gated_service_only_while_it_stays_inactive() -> None:
    gated = {"setup": [], "start": ["__source-start"]}

    assert "nothing started" in conformance.service_note("agent-vault", gated, [])
    with pytest.raises(AssertionError, match="without a configuration opt-in"):
        conformance.service_note("agent-vault", gated, [41])
    with pytest.raises(AssertionError, match="declares start but no service is live"):
        conformance.service_note("agent-remote-driver", gated, [])
    assert conformance.service_note("agent-remote-driver", gated, [41]).endswith("live pids=[41]")


def test_health_accepts_agent_containers_without_a_live_service() -> None:
    name = "agent-containers"
    setup, start = install_callbacks(name)

    assert conformance.service_note(name, {"setup": setup, "start": start}, []).endswith("live pids=[]")


def test_gate_refuses_unrouted_lifecycle_unless_the_host_is_disposable() -> None:
    kinds = {"worktree-manager": "private", "agent-ssh-service": "unrouted"}

    with pytest.raises(conformance.StepRefused, match="no private routing for agent-ssh-service"):
        conformance.gate(kinds, disposable=False)
    assert "disposable host" in conformance.gate(kinds, disposable=True)
    assert conformance.gate({"agent-logger": "command-only"}, disposable=False)
    assert guard.disposable_host({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"})
    assert not guard.disposable_host({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "self-hosted"})
    assert guard.disposable_host({}, explicit=True)


def test_produce_prerequisites_name_a_missing_feed_and_a_shared_work_root(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    clone, work = tmp_path / "clone", tmp_path / "work"
    clone.mkdir()
    work.mkdir()
    feed = "https://feed.invalid/simple"
    consulted: list[Path] = []
    shared: set[Path] = set()

    def index(env: dict[str, str]) -> tuple[str, None] | None:
        consulted.append(Path.cwd().resolve())
        return (feed, None) if env.get("UV_DEFAULT_INDEX") == feed else None

    def check(path: Path, *, ancestor: bool = False) -> None:
        if path in shared:
            raise PermissionError("bytecode cache ownership is not private")

    permissions = SimpleNamespace(check=check, check_ancestors=lambda path: None)
    monkeypatch.setitem(sys.modules, "governed_feed_trust", SimpleNamespace(_validated_trusted_index_url=index))
    monkeypatch.setitem(sys.modules, "agent_procutil", SimpleNamespace(python_cache_permissions=permissions))

    assert producer.produce_prerequisites(work, {"UV_DEFAULT_INDEX": feed}, cwd=clone) == []
    assert consulted == [clone.resolve()]  # uv project configuration is the clone's, not the caller's

    shared.add(work)
    missing = producer.produce_prerequisites(work, {"UV_DEFAULT_INDEX": "https://pypi.org/simple"}, cwd=clone)
    assert len(missing) == 2
    assert "not privately owned" in missing[0]
    assert "governed package feed" in missing[1]

    # The public-runner toolchain needs no governed feed; the work root must still be private.
    consulted.clear()
    public = producer.produce_prerequisites(work, {}, cwd=clone, toolchain_source="seasoned-public")
    assert len(public) == 1 and "not privately owned" in public[0]
    assert consulted == []


def test_public_toolchain_source_is_refused_off_github_hosted_runners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    work = tmp_path / "work"

    with pytest.raises(SystemExit, match="only for GitHub-hosted runners"):
        conformance.main([
            "run", "--app", "worktree-manager", "--work-root", str(work),
            "--toolchain-source", "seasoned-public",
        ])
    assert not work.exists()
    assert guard.github_hosted({"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"})


def test_preexisting_services_must_survive_with_their_identity(tmp_path: Path) -> None:
    before = {
        "a.json": (10, 5000, None), "port:9847": (None, 9847, None), "b.json": (11, None, None),
        "c.json": (12, 5001, "1.0"),
    }
    after = {"a.json": (13, 5000, None), "port:9847": (None, 9847, None), "c.json": (12, 5001, "1.1")}

    assert guard.service_problems(before, after) == [
        "a.json: pre-existing service changed [10, 5000, None] -> [13, 5000, None]",
        "b.json: pre-existing service [11, None, None] disappeared",
        "c.json: pre-existing service changed [12, 5001, '1.0'] -> [12, 5001, '1.1']",
    ]
    assert guard.live_services(
        [], [9847, 9848], listening=lambda port: port == 9847,
    ) == {"port:9847": (None, 9847, None)}
    routes = {name: tmp_path / f"{name}.json" for name in ("up", "lost", "pipe")}
    routes["up"].write_text(json.dumps({"active": {"pid": 30, "port": 7000, "version": "2.0"}}), encoding="utf-8")
    routes["lost"].write_text(json.dumps({"pid": 31, "port": 7001}), encoding="utf-8")
    routes["pipe"].write_text(json.dumps({"pid": 32}), encoding="utf-8")
    assert guard.live_services(
        routes.values(), [], alive=lambda pid: True, listening=lambda port: port == 7000,
    ) == {str(routes["up"]): (30, 7000, "2.0"), str(routes["pipe"]): (32, None, None)}


def test_unreadable_profile_surfaces_are_errors_but_absent_ones_are_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert guard.tree_entries(tmp_path / "absent") == {}
    assert guard.top_level_entries(tmp_path / "absent") == {}
    (tmp_path / "locked").mkdir()
    scandir = os.scandir

    def guarded(path: str | os.PathLike[str]) -> object:
        if Path(str(path)).name == "locked":
            raise PermissionError(13, "denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", guarded)
    _, errors = guard.snapshot({
        "tree": lambda: guard.tree_entries(tmp_path),
        "home": lambda: guard.top_level_entries(tmp_path / "locked"),
    })
    assert [error.split(":", 2)[:2] for error in errors] == [["tree", " PermissionError"], ["home", " PermissionError"]]

    def crontab(code: int, stderr: str = "") -> dict[str, str]:
        result = SimpleNamespace(returncode=code, stdout="0 * * * * job\n", stderr=stderr)
        monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: result)
        return guard.crontab()

    assert crontab(0) == {"0 * * * * job": "line"}
    assert crontab(1, "no crontab for runner\n") == {}
    with pytest.raises(RuntimeError, match="Permission denied"):
        crontab(1, "crontab: Permission denied\n")


def test_residual_processes_are_reported_never_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    signalled: list[int] = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: signalled.append(pid))
    monkeypatch.setattr(guard, "pid_alive", lambda pid: True)
    monkeypatch.setattr(guard, "port_open", lambda port: False)
    monkeypatch.setattr(guard, "wait_until", lambda predicate, **_: predicate())
    run = SimpleNamespace(
        lifecycle=object(), pids={"svc": {4242}}, listeners=set(), own={1},
        _scan=lambda: ["4343:unrelated process that names the fixture root"],
    )

    with pytest.raises(AssertionError, match="residual after stop"):
        conformance.Conformance.residual(run)  # type: ignore[arg-type]
    assert signalled == []


def test_applications_are_discovered_from_the_resolved_source_not_the_working_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()  # the working tree no longer declares the application
    clone = tmp_path / "work" / "src"
    (clone / "plugins" / "agent-x").mkdir(parents=True)
    (clone / "plugins" / "agent-x" / "application-source.json").write_text(
        json.dumps({"schema": roster.SOURCE_SCHEMA, "name": "agent-x"}), encoding="utf-8",
    )
    seeds = producer.Seeds("c" * 40, "a" * 40, "b" * 40, "d" * 40, False)
    produced: dict[str, object] = {}

    def produce(source: Path, work: Path, components: list[str], resolved: object, **_: object) -> Path:
        produced.update(source=source, components=list(components))
        return tmp_path / "footprint"

    monkeypatch.setattr(conformance, "resolve_seeds", lambda *args, **kwargs: seeds)
    monkeypatch.setattr(conformance, "checkout", lambda *args: clone)
    monkeypatch.setattr(conformance, "produce_prerequisites", lambda *args, **kwargs: [])
    monkeypatch.setattr(conformance, "produce", produce)
    run = SimpleNamespace(
        footprint=None, apps=["agent-x"], work=tmp_path / "work", deadline=0.0, real_env={},
        args=SimpleNamespace(tree=str(tree), main=False, commit=None, cold_cache=False, toolchain_source="governed"),
    )

    conformance.Conformance.produce(run)  # type: ignore[arg-type]
    assert produced == {"source": clone, "components": ["agent-x"]}


@pytest.mark.parametrize(("supported", "expected"), [(True, "seasoned-public"), (False, "governed")])
def test_public_toolchain_reaches_the_producer_only_when_its_source_supports_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, supported: bool, expected: str,
) -> None:
    clone = tmp_path / "work" / "src"
    (clone / "tools").mkdir(parents=True)
    option = '"--toolchain-source"' if supported else '"--published-applications"'
    (clone / "tools" / "bootstrap_manager_release.py").write_text(
        f"parser.add_argument({option})\n", encoding="utf-8",
    )
    (clone / "plugins" / "agent-x").mkdir(parents=True)
    (clone / "plugins" / "agent-x" / "application-source.json").write_text(
        json.dumps({"schema": roster.SOURCE_SCHEMA, "name": "agent-x"}), encoding="utf-8",
    )
    seen: dict[str, object] = {}
    monkeypatch.setattr(conformance, "resolve_seeds", lambda *args, **kwargs: producer.Seeds(
        "c" * 40, "a" * 40, "b" * 40, "d" * 40, True,
    ))
    monkeypatch.setattr(conformance, "checkout", lambda *args: clone)
    monkeypatch.setattr(conformance, "produce_prerequisites", lambda *args, toolchain_source, **kwargs: (
        seen.update(prerequisites=toolchain_source) or []
    ))
    monkeypatch.setattr(conformance, "produce", lambda *args, toolchain_source, **kwargs: (
        seen.update(producer=toolchain_source) or tmp_path / "footprint"
    ))
    run = SimpleNamespace(
        footprint=None, apps=["agent-x"], work=tmp_path / "work", deadline=0.0, real_env={},
        args=SimpleNamespace(tree=str(tmp_path), main=True, commit=None, cold_cache=False,
                             toolchain_source="seasoned-public"),
    )

    detail = conformance.Conformance.produce(run)  # type: ignore[arg-type]
    assert seen == {"prerequisites": expected, "producer": expected}
    assert ("predates --toolchain-source" in detail) is not supported

    monkeypatch.setattr(conformance, "produce_prerequisites", lambda *args, **kwargs: [producer.NO_GOVERNED_FEED])
    run.footprint = None
    with pytest.raises(conformance.StepRefused) as refused:
        conformance.Conformance.produce(run)  # type: ignore[arg-type]
    receipt = {"verdict": "incomplete", "unsettled_native_cleanup": 0,
               "steps": [{"name": "produce", "status": "refused", "detail": str(refused.value)}]}
    assert ("toolchain=governed (cccccccccccc predates" in str(refused.value)) is not supported
    assert conformance.only_governed_feed_missing(receipt)


def test_fixture_endpoints_must_be_new_owned_and_off_global_ports() -> None:
    endpoints = [
        guard.Endpoint("ok.json", 20, 6000),
        guard.Endpoint("reused.json", 10, 5000),
        guard.Endpoint("global.json", 21, 9847),
        guard.Endpoint("foreign.json", 99, None),
        guard.Endpoint("anonymous.json", None, 7000),
    ]

    problems = guard.private_endpoint_problems(
        endpoints, preexisting={"real.json": (10, 5000, "1.0")}, global_ports=[9847], owned={20, 10, 21},
    )

    assert problems == [
        "reused.json: routes to pre-existing service pid 10",
        "reused.json: routes to pre-existing service port 5000",
        "global.json: routes to shared global port 9847",
        "foreign.json: pid 99 is not a fixture-rooted process",
        "anonymous.json: publishes no process identity",
    ]


@pytest.mark.parametrize(("content", "expected"), [
    ({"active": {"pid": 5, "port": 6000, "version": "1.2"}}, (5, 6000, "1.2")),
    ({"pid": 6, "endpoint": "127.0.0.1:6001"}, (6, 6001, None)),
    ({"pid": 7, "endpoint": r"\\.\pipe\x", "transport": "pipe"}, (7, None, None)),
    ({"pid": True, "port": -1}, (None, None, None)),
    ("not json", None),
])
def test_read_endpoint_accepts_routing_marker_shapes(tmp_path: Path, content: object, expected: object) -> None:
    path = tmp_path / "active.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")

    endpoint = guard.read_endpoint(path)

    assert (endpoint and (endpoint.pid, endpoint.port, endpoint.version)) == expected


def test_survey_covers_new_legacy_and_overridden_routes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    paths, ports = conformance.survey_locations(home, {
        "AGENT_DISPATCH_INSTALL_DIR": str(tmp_path / "dispatch"),
        "AGENT_DISPATCH_RUN_DIR": str(tmp_path / "run"),
    })

    assert home / ".copilot-extensions/apps/worktree-manager/mux-daemon-routing/active.json" in paths
    assert home / ".worktree-manager/mux-daemon-routing/active.json" in paths
    assert tmp_path / "dispatch/run/endpoint.json" in paths
    assert tmp_path / "run/endpoint.json" in paths
    assert len(paths) == len(set(paths))
    assert ports == [9847]


def test_discover_reads_declared_sources_and_names_components(tmp_path: Path) -> None:
    def declare(directory: str, record: object) -> None:
        path = tmp_path / directory / "application-source.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(record), encoding="utf-8")

    declare("services/chat", {"schema": roster.SOURCE_SCHEMA, "name": "agent-chat-service"})
    declare("plugins/agent-ssh", {"schema": roster.SOURCE_SCHEMA, "name": "agent-ssh"})
    declare("worktree-manager", {"schema": roster.SOURCE_SCHEMA, "name": "worktree-manager"})
    declare("apps/agent-ssh", {"schema": roster.SOURCE_SCHEMA, "name": "shadow"})
    declare("plugins/other", {"schema": "other", "name": "other"})

    assert roster.discover(tmp_path) == {
        "agent-chat-service": roster.Source("agent-chat-service", "services/chat", "chat-service"),
        "agent-ssh": roster.Source("agent-ssh", "plugins/agent-ssh", "agent-ssh"),
        "worktree-manager": roster.Source("worktree-manager", "worktree-manager", "worktree-manager"),
    }


def test_subset_composition_includes_first_party_application_dependencies(tmp_path: Path) -> None:
    def project(directory: str, text: str) -> roster.Source:
        path = tmp_path / directory / "pyproject.toml"
        path.parent.mkdir(parents=True)
        path.write_text(text, encoding="utf-8")
        return roster.Source(directory.split("/")[-1], directory, roster.component_name(directory))

    sources = {source.app: source for source in (
        project("services/dispatch", '[project]\nname = "svc"\ndependencies = ["Core_Lib>=1", "requests"]\n'),
        project("plugins/core", (
            '[project]\nname = "core-lib"\ndependencies = ["fleet[relay]"]\n'
            '[project.optional-dependencies]\nunused = ["extra-app"]\n'
        )),
        project("plugins/fleet", (
            '[project]\nname = "fleet"\ndependencies = []\n'
            '[project.optional-dependencies]\nrelay = ["ssh-dist>=1"]\n'
            '[tool.copilot-extensions.application-sources]\nssh-dist = "standalone:ssh-service"\n'
        )),
        project("services/ssh", '[project]\nname = "ssh-dist"\n'),
        project("plugins/extra-app", '[project]\nname = "extra-app"\n'),
    )}

    assert roster.application_closure(tmp_path, ["dispatch"], sources) == [
        "dispatch", "core", "fleet", "ssh",
    ]
    assert roster.application_closure(tmp_path, ["extra-app"], sources) == ["extra-app"]


def test_footprint_projection_drops_composed_dependencies_but_keeps_ipc_edges(tmp_path: Path) -> None:
    prepared = tmp_path / "prepared"
    rows = [
        {"name": "svc", "version": "1.0", "dependencies": []},
        {"name": "shared-root-lib", "version": "1.0", "dependencies": []},
        {"name": "broker", "version": "1.0", "dependencies": []},
        {"name": "client", "version": "1.0", "dependencies": ["broker"]},
    ]
    for name in ("svc", "shared-root-lib", "broker", "client"):
        (prepared / "apps" / name).mkdir(parents=True)
        (prepared / "apps" / name / "application.json").write_text(name, encoding="utf-8")
    record = {"schema": "copilot-extensions.application-footprint", "version": 1, "apps": rows}
    (prepared / "footprint.json").write_text(json.dumps(record), encoding="utf-8")

    path, kept = roster.select_footprint(prepared, ["client", "svc"], tmp_path / "selected")

    assert (path, kept) == (tmp_path / "selected", ["svc", "broker", "client"])
    assert json.loads((path / "footprint.json").read_text(encoding="utf-8")) == {
        **record, "apps": [rows[0], rows[2], rows[3]],
    }
    assert sorted(p.name for p in (path / "apps").iterdir()) == ["broker", "client", "svc"]
    assert (path / "apps" / "client" / "application.json").read_text(encoding="utf-8") == "client"
    assert roster.select_footprint(prepared, ["svc", "shared-root-lib", "client"], tmp_path / "all") == (
        prepared, ["svc", "shared-root-lib", "broker", "client"],
    )
    assert not (tmp_path / "all").exists()
    with pytest.raises(ValueError, match="no application"):
        roster.select_footprint(prepared, ["absent"], tmp_path / "absent")


def test_command_probes_detect_a_launcher_that_drops_arguments() -> None:
    def result(code: int, stdout: str, stderr: str = "") -> SimpleNamespace:
        return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)

    shown = result(0, "usage: tool [--version]\n")

    assert conformance.arguments_dropped(shown, result(0, "tool 1.2.3\n")) is None
    assert conformance.arguments_dropped(shown, result(2, "", "error: unrecognized arguments: --version\n")) is None
    assert "identical results" in str(conformance.arguments_dropped(shown, result(0, "usage: tool [--version]\n")))
    status = result(1, "", "no project registered\n")
    assert "identical results" in str(conformance.arguments_dropped(status, status))


def test_windows_slot_depth_preflight_names_only_overlong_slots() -> None:
    slots = {"short": Path("C:/w") / "a", "deep": Path("C:/w") / ("v" * conformance.WINDOWS_DIRECTORY_LIMIT)}

    assert conformance.deep_slots(slots) == {"deep": len(str(slots["deep"]))}


def test_main_mode_requires_one_exact_promoted_source_commit() -> None:
    commit = "a" * 40

    assert producer.main_source_commit({"x": commit, "y": commit}) == commit
    for commits in ({"x": commit, "y": "b" * 40}, {"x": "abc"}, {"x": ""}):
        with pytest.raises(ValueError, match="one exact source commit"):
            producer.main_source_commit(commits)
