"""Namespace reads replay a contract gate's launch only while its inputs hold."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from agent_bridge import namespace_launch_plan
from agent_bridge.agent_registry import CliNamespaceResolver
from agent_bridge.namespace_launch_plan import PLAN_REQUEST, NamespaceLaunchPlanner

pytestmark = pytest.mark.skipif(os.name != "posix", reason="launch plans are POSIX-only")

_APP = """\
import json, os, sys
leak = "leak" if os.environ.get("COPILOT_EXTENSIONS_LAUNCH_PLAN") else "clean"
name = f"{os.environ.get('FAKE_AGENT', 'missing')}@{os.path.basename(os.getcwd())}:{leak}"
print(json.dumps([{"name": name, "state": "available"}]))
"""

_CONTEXT = """\
import os, pwd
def resolve_installation_mode(*, legacy_root, payload_root=None, plugin_id=None,
                              durable_home=None, **_):
    profile = pwd.getpwuid(os.getuid()).pw_dir
    home = durable_home or os.path.join(profile, ".copilot-extensions")
    with open(os.path.join(legacy_root, "mode.txt"), encoding="utf-8") as handle:
        return {"mode": handle.read().strip(), "plugin": plugin_id,
                "activation": os.path.exists(os.path.join(home, "activation.json"))}
def validate_context_receipt(context, durable_home, **_):
    return {"context": context}
"""

_EMIT = (
    "import json, os, sys; print(json.dumps({"
    '"contract": "copilot-extensions.launch-plan/v1", "runtimeRoot": sys.argv[1], '
    '"checks": json.loads(sys.argv[2]), "argv": sys.argv[3:], "cwd": os.getcwd(), '
    '"environment": dict(os.environ)}))'
)


class Provider:
    """A payload binstub whose runtime gate counts its own passes."""

    def __init__(self, root: Path, *, marker: bool = True, checks: list[list[str]] | None = None,
                 honors_request: bool = True, plan_delay: float = 0) -> None:
        self.payload = root / "payload"
        self.legacy = root / "legacy"
        self.runtime = root / "runtime"
        self.slot = self.runtime / "versions" / "1.0"
        self.log = root / "gate.log"
        self.python = self.slot / "bin" / "python"
        for directory in (self.payload / "bin", self.payload / "scripts/installation-context",
                          self.legacy, self.slot / "bin"):
            directory.mkdir(parents=True, exist_ok=True)
        (self.payload / "plugin.json").write_text("{}", encoding="utf-8")
        (self.payload / "scripts/installation-context/installation_context.py").write_text(
            _CONTEXT, encoding="utf-8")
        (self.legacy / "mode.txt").write_text("namespaced", encoding="utf-8")
        (self.runtime / "current-version").write_text("1.0\n", encoding="utf-8")
        (self.slot / ".install-complete.json").write_text("{}", encoding="utf-8")
        self.python.symlink_to(sys.executable)
        app = self.slot / "app.py"
        app.write_text(_APP, encoding="utf-8")
        checks = checks if checks is not None else [[
            "status", "--payload-root", str(self.payload), "--plugin-id", "fake",
            "--legacy-root", str(self.legacy),
        ]]
        request = ""
        if honors_request:
            request = (
                'if [ "$plan" = v1 ]; then\n'
                + (f"  sleep {plan_delay}\n" if plan_delay else "")
                + f"  exec '{self.python}' -c '{_EMIT}' '{self.runtime}' '{json.dumps(checks)}' "
                f"'{self.python}' '{app}'\nfi\n"
            )
        gate = self.payload / "scripts" / "runtime-gate.sh"
        gate.write_text(
            "#!/usr/bin/env bash\n"
            + ("# Launch-plan contract: v1\n" if marker else "")
            + f"echo pass >> '{self.log}'\n"
            'plan="${COPILOT_EXTENSIONS_LAUNCH_PLAN:-}"\n'
            "unset COPILOT_EXTENSIONS_LAUNCH_PLAN\n"
            f"cd '{self.payload}'\n"
            + request
            + f"exec '{self.python}' '{app}'\n",
            encoding="utf-8",
        )
        self.shim = self.payload / "bin" / "fake"
        self.shim.write_text(f"#!/usr/bin/env bash\nexec bash '{gate}' \"$@\"\n", encoding="utf-8")
        self.shim.chmod(0o755)
        self.cmd = [str(self.shim), "namespace-list"]

    @property
    def passes(self) -> int:
        return len(self.log.read_text(encoding="utf-8").splitlines()) if self.log.exists() else 0


class Runner:
    """Observed-run seam recording what the bridge actually launched."""

    def __init__(self, fail_planned: bool = False) -> None:
        self.calls: list[tuple[list[str], dict[str, str] | None, str | None]] = []
        self.timeouts: list[float] = []
        self.fail_planned = fail_planned

    async def __call__(
        self,
        cmd: list[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append((list(cmd), None if env is None else dict(env), cwd))
        self.timeouts.append(timeout)
        if self.fail_planned and env is not None:
            raise FileNotFoundError(cmd[0])
        return await asyncio.to_thread(
            subprocess.run, cmd, capture_output=True, text=True, timeout=timeout, env=env, cwd=cwd,
        )


@pytest.fixture
def provider(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Provider:
    monkeypatch.setenv("FAKE_AGENT", "agent")
    monkeypatch.delenv(PLAN_REQUEST, raising=False)
    provider = Provider(tmp_path / "checkout" / "plugins")
    # Shaped like a source checkout: the gate's fallback capture helper sits
    # beside the payload, and a gate helper is a symlink into shared files.
    capture = tmp_path / "checkout/libs/agent-procutil/src/agent_procutil/native_capture.sh"
    capture.parent.mkdir(parents=True)
    capture.write_text("", encoding="utf-8")
    shared = tmp_path / "checkout/shared/bootstrap-uv.sh"
    shared.parent.mkdir(parents=True)
    shared.write_text("", encoding="utf-8")
    helper = provider.payload / "scripts/_bootstrap_python/bootstrap-uv.sh"
    helper.parent.mkdir(parents=True)
    helper.symlink_to(shared)
    return provider


def _planner(provider: Provider) -> NamespaceLaunchPlanner:
    planner = NamespaceLaunchPlanner()
    assert planner.accepts([str(provider.shim)], ["namespace-list"])
    return planner


async def _calls(
    planner: NamespaceLaunchPlanner, provider: Provider, runner: Runner, count: int,
) -> list[str]:
    return [
        (await planner.run(list(provider.cmd), runner, timeout=30)).stdout
        for _ in range(count)
    ]


@pytest.mark.asyncio
async def test_replays_launch_after_two_matching_gate_passes(provider: Provider) -> None:
    planner, runner = _planner(provider), Runner()
    outputs = await _calls(planner, provider, runner, 4)

    assert provider.passes == 2
    assert len(set(outputs)) == 1
    assert json.loads(outputs[0])[0]["name"] == "agent@payload:clean"
    for argv, env, cwd in runner.calls:
        assert argv[0] == str(provider.python)
        assert env is not None and PLAN_REQUEST not in env
        assert cwd == str(provider.payload)


def _change_check(provider: Provider, _monkeypatch: pytest.MonkeyPatch) -> None:
    (provider.legacy / "mode.txt").write_text("legacy", encoding="utf-8")


def _change_gate_file(provider: Provider, _monkeypatch: pytest.MonkeyPatch) -> None:
    gate = provider.payload / "scripts" / "runtime-gate.sh"
    stamp = gate.stat().st_mtime_ns + 10**9
    os.utime(gate, ns=(stamp, stamp))


def _change_slot(provider: Provider, _monkeypatch: pytest.MonkeyPatch) -> None:
    (provider.slot / ".install-complete.json").write_text('{"v": 2}', encoding="utf-8")


def _change_environment(_provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAKE_AGENT", "other")


def _remove_fallback_capture(provider: Provider, _monkeypatch: pytest.MonkeyPatch) -> None:
    checkout = provider.payload.parent.parent
    (checkout / "libs/agent-procutil/src/agent_procutil/native_capture.sh").unlink()


def _change_symlinked_helper_target(
    provider: Provider, _monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = (provider.payload / "scripts/_bootstrap_python/bootstrap-uv.sh").resolve()
    target.write_text("changed\n", encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", [
        _change_check, _change_gate_file, _change_slot, _change_environment,
        _remove_fallback_capture, _change_symlinked_helper_target,
    ],
)
async def test_admission_input_change_returns_to_gate(
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Provider, pytest.MonkeyPatch], None],
) -> None:
    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 3)
    assert provider.passes == 2

    change(provider, monkeypatch)
    output = (await planner.run(list(provider.cmd), runner, timeout=30)).stdout

    assert provider.passes == 3
    expected = "other" if change is _change_environment else "agent"
    assert json.loads(output)[0]["name"] == f"{expected}@payload:clean"


@pytest.mark.asyncio
async def test_preferred_interpreter_becoming_executable_returns_to_gate(
    provider: Provider,
) -> None:
    preferred = provider.slot / ".venv" / "bin" / "python"
    preferred.parent.mkdir(parents=True)
    preferred.write_text("", encoding="utf-8")
    preferred.chmod(0o644)
    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 3)
    assert provider.passes == 2

    preferred.chmod(0o755)
    await planner.run(list(provider.cmd), runner, timeout=30)

    assert provider.passes == 3


@pytest.mark.asyncio
async def test_unlistable_gate_directory_never_replays(provider: Provider) -> None:
    if sys.platform != "win32" and os.geteuid() == 0:
        pytest.skip("root bypasses directory read permission")
    scripts = provider.payload / "scripts"
    scripts.chmod(0o311)
    try:
        planner, runner = _planner(provider), Runner()
        await _calls(planner, provider, runner, 4)
    finally:
        scripts.chmod(0o755)

    assert provider.passes == 4


@pytest.mark.asyncio
async def test_check_evaluation_writes_no_bytecode_into_payload(
    provider: Provider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "dont_write_bytecode", False)
    monkeypatch.setattr(sys, "pycache_prefix", None)
    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 3)

    assert provider.passes == 2
    assert not list(provider.payload.rglob("__pycache__"))


@pytest.mark.asyncio
async def test_gate_without_contract_runs_observed_binstub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGENT", "agent")
    provider, runner = Provider(tmp_path, marker=False), Runner()
    await _calls(_planner(provider), provider, runner, 3)

    assert provider.passes == 3
    assert [call[0] for call in runner.calls] == [provider.cmd] * 3
    # Declined reads keep the caller's execution timeout, as without a planner.
    assert runner.timeouts == [30] * 3


@pytest.mark.asyncio
async def test_gate_output_without_plan_is_the_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGENT", "agent")
    provider, runner = Provider(tmp_path, honors_request=False), Runner()
    outputs = await _calls(_planner(provider), provider, runner, 3)

    assert provider.passes == 3
    assert runner.calls == []
    assert json.loads(outputs[-1])[0]["name"] == "agent@payload:clean"


@pytest.mark.asyncio
async def test_unrecognized_check_never_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGENT", "agent")
    legacy = tmp_path / "legacy"
    provider = Provider(tmp_path, checks=[[
        "status", "--legacy-root", str(legacy), "--unreviewed", "x",
    ]])
    runner = Runner()
    await _calls(_planner(provider), provider, runner, 4)

    assert provider.passes == 4


@pytest.mark.asyncio
async def test_launch_failure_falls_back_to_binstub(provider: Provider) -> None:
    planner, runner = _planner(provider), Runner(fail_planned=True)
    output = (await planner.run(list(provider.cmd), runner, timeout=30)).stdout

    assert [call[0][0] for call in runner.calls] == [str(provider.python), str(provider.shim)]
    assert json.loads(output)[0]["name"] == "agent@payload:clean"
    assert planner._plan is None


@pytest.mark.asyncio
async def test_plan_request_timeout_propagates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FAKE_AGENT", "agent")
    provider = Provider(tmp_path, plan_delay=5)
    with pytest.raises(subprocess.TimeoutExpired):
        await _planner(provider).run(list(provider.cmd), Runner(), timeout=0.5)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage, plannings", [("_compute_fingerprint", 3), ("_request_plan", 2)])
async def test_stalled_planning_is_bounded_and_never_stacked(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, stage: str, plannings: int,
) -> None:
    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 1)
    release, started = threading.Event(), []
    original = getattr(NamespaceLaunchPlanner, stage)

    def stalled(self: NamespaceLaunchPlanner, *args: object) -> object:
        started.append(args)
        release.wait(10)
        return original(self, *args)

    monkeypatch.setattr(NamespaceLaunchPlanner, stage, stalled)
    begin = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        await planner.run(list(provider.cmd), runner, timeout=0.5)
    assert time.monotonic() - begin < 5

    output = (await planner.run(list(provider.cmd), runner, timeout=30)).stdout
    assert json.loads(output)[0]["name"] == "agent@payload:clean"
    assert runner.calls[-1][0] == provider.cmd
    assert len(started) == 1

    release.set()
    worker = planner._worker
    assert worker is not None
    await asyncio.wait([worker], timeout=10)
    await planner.run(list(provider.cmd), runner, timeout=30)
    assert len(started) == plannings


@pytest.mark.asyncio
async def test_redirected_home_activation_change_returns_to_gate(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    durable = tmp_path / "home" / ".copilot-extensions"
    durable.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(durable.parent))
    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 3)
    assert provider.passes == 2

    (durable / "activation.json").write_text("{}", encoding="utf-8")
    await planner.run(list(provider.cmd), runner, timeout=30)

    assert provider.passes == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("context", ["cwd", "pwd", "manifest"])
async def test_unfingerprinted_launch_context_keeps_gate(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, context: str,
) -> None:
    planner, runner = _planner(provider), Runner()
    if context == "cwd":
        monkeypatch.chdir(provider.payload / "bin")
    elif context == "pwd":
        monkeypatch.setenv("PWD", str(provider.payload))
    else:
        (provider.payload / "plugin.json").unlink()
    await _calls(planner, provider, runner, 3)

    assert [call[0] for call in runner.calls] == [provider.cmd] * 3
    assert provider.passes == 3
    assert runner.timeouts == [30] * 3


def test_unset_home_keeps_gate(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HOME")
    assert not NamespaceLaunchPlanner().accepts([str(provider.shim)], ["namespace-list"])


@pytest.mark.asyncio
async def test_stalled_payload_check_is_bounded(
    provider: Provider, monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def stalled(_payload: Path) -> bool:
        release.wait(3)
        return False

    monkeypatch.setattr(namespace_launch_plan, "_within_payload", stalled)
    planner = NamespaceLaunchPlanner()
    begin = time.monotonic()
    try:
        assert planner.accepts([str(provider.shim)], ["namespace-list"])
        with pytest.raises(subprocess.TimeoutExpired):
            await planner.run(list(provider.cmd), Runner(), timeout=0.5)
        assert time.monotonic() - begin < 2
    finally:
        release.set()
        if planner._worker is not None:
            await asyncio.wait([planner._worker], timeout=10)


@pytest.mark.parametrize("command, arguments", [
    (["fake"], ["namespace-list"]),
    (["bin/fake"], ["namespace-list"]),
    (["/opt/fake/libexec/fake"], ["namespace-list"]),
    (None, ["--fleet-repository", "/r", "namespace-list"]),
    (None, ["namespace-resolve", "x"]),
])
def test_accepts_only_payload_binstub_list_reads(
    provider: Provider, command: list[str] | None, arguments: list[str],
) -> None:
    planner = NamespaceLaunchPlanner()
    assert not planner.accepts(command or [str(provider.shim)], arguments)


@pytest.mark.asyncio
@pytest.mark.parametrize("observe_cpu", ["0", "1"])
async def test_resolver_list_replays_through_active_reader(
    provider: Provider, monkeypatch: pytest.MonkeyPatch, observe_cpu: str,
) -> None:
    monkeypatch.setenv("AGENT_BRIDGE_READER_CPU_OBSERVATION", observe_cpu)
    resolver = CliNamespaceResolver("codespace", "fake", None, command=[str(provider.shim)])
    names: list[list[str]] = []
    for _ in range(3):
        resolver.invalidate_list_cache()
        names.append([agent.name for agent in await resolver.list()])

    assert names == [["agent@payload:clean"]] * 3
    assert provider.passes == 2


@pytest.mark.asyncio
async def test_bash_env_keeps_reads_on_gate(
    provider: Provider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    startup = tmp_path / "bash-env.sh"
    startup.write_text("export FAKE_AGENT=agent\n", encoding="utf-8")
    monkeypatch.setenv("BASH_ENV", str(startup))
    resolver = CliNamespaceResolver("codespace", "fake", None, command=[str(provider.shim)])

    async def names() -> list[str]:
        resolver.invalidate_list_cache()
        return [agent.name for agent in await resolver.list()]

    for _ in range(3):
        assert await names() == ["agent@payload:clean"]
    startup.write_text("export FAKE_AGENT=other\n", encoding="utf-8")

    assert await names() == ["other@payload:clean"]
    assert provider.passes == 4


@pytest.mark.asyncio
async def test_footprint_switch_and_new_app_marker_invalidate_cached_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Changing install-footprint or publishing apps/<app>/current-version invalidates a warm cache."""
    monkeypatch.setenv("FAKE_AGENT", "agent")
    home = tmp_path / "home"
    suite = home / ".copilot-extensions"
    suite.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    provider = Provider(tmp_path)
    # Place runtime_root at legacy ~/.fake so resolve-runtime's candidate is ~/.copilot-extensions/apps/fake.
    legacy_app = home / ".fake"
    provider.runtime.rename(legacy_app)
    provider.runtime = legacy_app
    provider.slot = legacy_app / "versions" / "1.0"
    provider.python = provider.slot / "bin" / "python"
    gate = provider.payload / "scripts" / "runtime-gate.sh"
    gate.write_text(
        gate.read_text(encoding="utf-8").replace(str(tmp_path / "runtime"), str(legacy_app)),
        encoding="utf-8",
    )

    planner, runner = _planner(provider), Runner()
    await _calls(planner, provider, runner, 3)
    assert provider.passes == 2

    # 1. Switching install-footprint to "new" after warming invalidates replay.
    (suite / "install-footprint").write_text("new\n", encoding="utf-8")
    await planner.run(list(provider.cmd), runner, timeout=30)
    assert provider.passes == 3

    # Warm again under selector=new while apps/fake/current-version is still absent.
    await _calls(planner, provider, runner, 2)
    assert provider.passes == 4

    # 2. Publishing a previously absent new-root current-version invalidates replay.
    new_app = suite / "apps" / "fake"
    new_app.mkdir(parents=True)
    (new_app / "current-version").write_text("2.0\n", encoding="utf-8")
    await planner.run(list(provider.cmd), runner, timeout=30)
    assert provider.passes == 5

