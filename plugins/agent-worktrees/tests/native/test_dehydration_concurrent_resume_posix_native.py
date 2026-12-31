"""Opt-in live native Linux tmux + Bridge concurrent-resume qualification for checkout dehydration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
import http.server
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import threading
import time
from typing import TYPE_CHECKING, Any, TypeVar, cast
from uuid import uuid4

import pytest

from agent_procutil import no_window_kwargs
from agent_procutil.owned_process import run_caller_owned
from agent_remote_driver.session_host.client import SessionHostClient
from agent_remote_driver.session_host.osutil import pid_alive
from agent_worktrees.git_repository_environment import repository_identity_env
from agent_worktrees.procs import checkout_retirement_blocker

pytestmark = [
    pytest.mark.timeout(240),
    pytest.mark.skipif(
        os.name != "posix" or os.environ.get("COPILOT_DRIVER_HEADED_MUX_E2E") != "1",
        reason="Explicitly select the isolated native POSIX Copilot lane",
    ),
]

_T = TypeVar("_T")


def _until(
    check: Callable[[], _T | None],
    label: str,
    timeout: float = 30,
    diagnostic: Callable[[], str] | None = None,
) -> _T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = check()
        except AssertionError as error:
            raise AssertionError(str(error) + ("\n" + diagnostic() if diagnostic else "")) from error
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError(label + ("\n" + diagnostic() if diagnostic else ""))


def _backend_execution(attempt: Path) -> tuple[Path, dict[str, Any]] | None:
    matches: list[tuple[Path, dict[str, Any]]] = []
    for path in attempt.glob("*.execution.json"):
        receipt = json.loads(path.read_text(encoding="utf-8"))
        if any(
            event["phase"] == "process-spawned" and event["details"]["boundary"] == "backend-command"
            for event in receipt["events"]
        ):
            matches.append((path, receipt))
    assert len(matches) <= 1, "The caller published more than one native backend execution"
    return matches[0] if matches else None


def _bridge_prompt(
    state: dict[str, Any],
    *,
    native: str,
    prompt: str,
    refused: bool,
    environment: dict[str, str],
    cwd: Path,
) -> None:
    python = environment.get("COPILOT_DRIVER_BRIDGE_PYTHON")
    assert python and Path(python).is_absolute() and Path(python).is_file(), (
        "Native qualification requires the selected Bridge consumer environment"
    )
    root = Path(__file__).resolve().parents[4]
    result = run_caller_owned(
        [
            python, "-I", "-B", "-X", "utf8", "-c",
            "import asyncio,json,sys;sys.path.insert(0,sys.argv[1]);"
            "from test_copied_core_pickup import _bridge_existing_host;"
            "print(json.dumps(asyncio.run(_bridge_existing_host(**json.load(sys.stdin)))))",
            str(root / "plugins" / "agent-bridge" / "tests" / "native"),
        ],
        input_text=json.dumps({
            "state": state, "native": native, "prompt": prompt, "refused": refused,
        }),
        env=environment,
        cwd=cwd,
        timeout=25,
        max_stdout_bytes=65536,
        max_stderr_bytes=65536,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observation = json.loads(result.stdout)
    assert observation["session_id"] == native and observation["child_pid"] == state["child_pid"]
    if refused:
        assert observation["result"] == {"refused": True, "code": -32001}
    else:
        assert observation["result"]["stop_reason"] == "end_turn"
        assert any(event["type"] == "agent_message" for event in observation["events"]), (
            "Bridge did not observe the native response"
        )


async def _stop_native(state: dict[str, Any], *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    client: SessionHostClient | None = None
    try:
        remaining = max(0.5, deadline - time.monotonic())
        client = await asyncio.wait_for(SessionHostClient.connect(port=state["port"]), timeout=remaining)
        remaining = max(0.5, deadline - time.monotonic())
        hello = await asyncio.wait_for(client.attach(nonce=state["nonce"].encode()), timeout=remaining)
        assert hello.child_pid == state["child_pid"]
        remaining = max(0.5, deadline - time.monotonic())
        await asyncio.wait_for(client.terminate(), timeout=remaining)
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.close(), timeout=5.0)
            except Exception:
                pass


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    git = shutil.which("git", path=env.get("PATH"))
    assert git, "Native dehydration qualification requires real git"
    result = run_caller_owned(
        [git, *args],
        cwd=cwd,
        env=repository_identity_env(env),
        timeout=30,
        max_stdout_bytes=65536,
        max_stderr_bytes=65536,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stdout}{result.stderr}"
    return str(result.stdout).strip()


def _parse_json_stdout(text: str) -> dict[str, Any]:
    stripped = text.strip()
    assert stripped, "Expected JSON stdout from native CLI"
    return cast(dict[str, Any], json.loads(stripped))


def _prepare_private_tmux_adapter(
    tmp_path: Path,
    *,
    binary: str,
    socket_path: str,
    command_log: Path,
) -> Path:
    mux_directory = tmp_path / "discovery"
    mux_directory.mkdir(parents=True, exist_ok=True)
    wrapper = mux_directory / "tmux"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        "for arg in \"$@\"; do\n"
        "    case \"$arg\" in\n"
        "        -L|-S|kill-server|-g)\n"
        "            echo \"Refused unscoped tmux argument: $arg\" >&2\n"
        "            exit 2\n"
        "            ;;\n"
        "    esac\n"
        "done\n"
        f"printf '%s\\n' \"$*\" >> {shlex.quote(str(command_log))}\n"
        f"exec {shlex.quote(binary)} -S {shlex.quote(socket_path)} -f /dev/null \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    return mux_directory


def test_posix_dehydrated_resume(tmp_path: Path) -> None:
    """Prove real Linux tmux + Bridge + Copilot concurrent resume on a dehydrated worktree."""
    if TYPE_CHECKING:
        from tools.plugin_test_command_safety import SANDBOX_ENV, private_mux_args
    else:
        from plugin_test_command_safety import SANDBOX_ENV, private_mux_args

    base_env = dict(os.environ)
    executable = base_env.get("COPILOT_NATIVE_TEST_EXECUTABLE")
    binary = base_env.get("TMUX_TEST_BIN") or shutil.which("tmux")
    bridge_python = base_env.get("COPILOT_DRIVER_BRIDGE_PYTHON")
    worktrees_root_env = base_env.get("COPILOT_DRIVER_WORKTREES_INSTALL")
    worktrees_console_env = base_env.get("COPILOT_DRIVER_WORKTREES_CONSOLE")
    assert executable and Path(executable).is_absolute() and Path(executable).is_file(), (
        "Set COPILOT_NATIVE_TEST_EXECUTABLE to native Linux copilot binary"
    )
    assert binary and Path(binary).is_file(), "Set TMUX_TEST_BIN or put tmux on PATH"
    assert bridge_python and Path(bridge_python).is_file(), (
        "Set COPILOT_DRIVER_BRIDGE_PYTHON to installed agent-bridge python"
    )
    assert worktrees_root_env and Path(worktrees_root_env).is_dir(), (
        "Set COPILOT_DRIVER_WORKTREES_INSTALL to installed agent-worktrees runtime root"
    )
    assert worktrees_console_env and Path(worktrees_console_env).is_file(), (
        "Set COPILOT_DRIVER_WORKTREES_CONSOLE to installed agent-worktrees console script"
    )

    worktrees_root = Path(worktrees_root_env).resolve()
    native_home = worktrees_root.parent
    worktrees_console = Path(worktrees_console_env).resolve()
    selected_python = worktrees_console.with_name("python")
    assert selected_python.is_file(), f"Installed worktrees python missing next to {worktrees_console}"

    # Keep the private tmux socket path well under Linux UNIX_PATH_MAX (108 bytes).
    sandbox_root = Path(base_env[SANDBOX_ENV]).resolve()
    mux_root = sandbox_root / f"m-{uuid4().hex[:6]}"
    mux_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    mux_args = private_mux_args(mux_root)
    assert len(mux_args) == 2 and mux_args[0] == "-S" and len(mux_args[1].encode("utf-8")) < 100

    copilot_home = tmp_path / "copilot-home"
    temporary = tmp_path / "temp"
    for directory in (copilot_home, temporary):
        directory.mkdir(parents=True, exist_ok=True)

    repo_root = Path(__file__).resolve().parents[4]
    source_scripts = repo_root / "plugins" / "agent-worktrees" / "scripts"
    installed_scripts = worktrees_root / "scripts"
    installed_scripts.mkdir(parents=True, exist_ok=True)
    for script_name in (
        "default-setup.sh",
        "launch-command.sh",
        "native-seed-boundary.sh",
        "native-seed-reply.sh",
        "native-seed-setup.sh",
        "reconcile-machine-settings.sh",
    ):
        target_script = installed_scripts / script_name
        if not target_script.exists():
            shutil.copy2(source_scripts / script_name, target_script)

    source_bin = repo_root / "worktree-manager" / "bin"
    pane_bin = worktrees_root / "bin"
    pane_bin.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_bin / "pane-wrapper.sh", pane_bin / "pane-wrapper.sh")

    wm_root = tmp_path / "wm-root"
    wm_slot = wm_root / "versions" / "0.22.15"
    wm_payload_bin = wm_slot / "payload" / "bin"
    wm_bootstrap = wm_slot / ".runtime-bootstrap"
    wm_payload_bin.mkdir(parents=True, exist_ok=True)
    wm_bootstrap.mkdir(parents=True, exist_ok=True)
    (wm_root / "current-version").write_text("0.22.15\n", encoding="utf-8")
    (wm_bootstrap / "runtime_launcher.py").write_text(
        'print("worktree-manager 0.22.15")\n', encoding="utf-8",
    )
    shutil.copy2(source_bin / "pane-wrapper.sh", wm_payload_bin / "pane-wrapper.sh")
    venv_proc = run_caller_owned(
        [str(selected_python), "-I", "-m", "venv", "--without-pip", str(wm_slot / ".venv")],
        cwd=tmp_path, timeout=60, max_stdout_bytes=8192, max_stderr_bytes=8192,
    )
    assert venv_proc.returncode == 0, venv_proc.stdout + venv_proc.stderr

    project_name = "native-dehyd-" + uuid4().hex[:8]
    worktree_id = "dehyd-live-" + uuid4().hex[:12]
    branch = f"worktree/{worktree_id}"
    target = "wt-" + worktree_id

    anchor = tmp_path / "anchor"
    wt_root = tmp_path / "worktrees"
    checkout = wt_root / worktree_id
    anchor.mkdir()
    wt_root.mkdir()
    (copilot_home / "config.json").write_text(
        json.dumps({"trustedFolders": [str(checkout), str(anchor)]}), encoding="utf-8",
    )

    requests: list[dict[str, Any]] = []

    class Provider(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_: object) -> None:
            pass

        def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            body = {
                "id": "dehyd-posix-fixture",
                "object": "chat.completion.chunk",
                "model": "gpt-4.1",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "DEHYD-POSIX-OK"},
                    "finish_reason": "stop",
                }],
            }
            self.wfile.write(("data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n").encode())
            self.wfile.flush()

    provider = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    provider.daemon_threads = True

    environment = {
        key: value for key, value in base_env.items()
        if (
            key == "COPILOT_DRIVER_BRIDGE_PYTHON"
            or key.startswith("COPILOT_EXTENSIONS_")
            or not key.startswith(("COPILOT_", "OTEL_"))
        )
        and key not in {
            "PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__",
            "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_API_TOKEN",
            "TMUX", "TMUX_PANE", "PSMUX_PANE", "PSMUX_SESSION",
            "TERM_PROGRAM", "BASH_ENV",
        }
    }
    environment = repository_identity_env(environment)
    environment.update(
        COPILOT_EXTENSIONS_TEST_CONTAINED="1",
        COPILOT_DRIVER_BRIDGE_PYTHON=bridge_python,
        COPILOT_HOME=str(copilot_home),
        COPILOT_OFFLINE="true",
        COPILOT_PROVIDER_TYPE="openai",
        COPILOT_PROVIDER_BASE_URL=f"http://127.0.0.1:{provider.server_port}",
        COPILOT_PROVIDER_MODEL_ID="gpt-4.1",
        COPILOT_MODEL="gpt-4.1",
        USE_TGREP="false",
        HOME=str(native_home),
        AGENT_HOME=str(native_home),
        WORKTREE_MANAGER_ROOT=str(wm_root),
        WORKTREE_PANE_MIN_RUNTIME="0",
        WORKTREE_PANE_WAIT_TIMEOUT="0",
        TMPDIR=str(temporary),
        TEMP=str(temporary),
        TMP=str(temporary),
    )

    command_log = tmp_path / "mux-commands.txt"
    mux_directory = _prepare_private_tmux_adapter(
        tmp_path, binary=binary, socket_path=mux_args[1], command_log=command_log,
    )
    environment["PATH"] = os.pathsep.join((str(mux_directory), environment.get("PATH", "")))

    def query_mux(action: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [binary, *mux_args, action, *arguments],
            env=environment, cwd=tmp_path, capture_output=True, text=True,
            encoding="utf-8", timeout=10, **no_window_kwargs(),
        )

    def run_aw(*args: str, cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(worktrees_console), "--project", project_name, *args],
            env=environment, cwd=cwd or anchor, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout, **no_window_kwargs(),
        )

    inrepo = anchor / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    inrepo.parent.mkdir(parents=True, exist_ok=True)
    inrepo.write_text(json.dumps({"default_branch": "dev"}), encoding="utf-8")
    (anchor / ".gitignore").write_text("dist/\n", encoding="utf-8")
    (anchor / "tracked.txt").write_text("base content\n", encoding="utf-8")
    _git(anchor, environment, "init", "-q", "-b", "dev")
    _git(anchor, environment, "add", ".")
    _git(
        anchor, environment,
        "-c", "user.name=Native Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-q", "-m", "init",
    )
    _git(anchor, environment, "worktree", "add", "-q", "-b", branch, str(checkout))
    (checkout / "wip.txt").write_text("unpushed wip payload\n", encoding="utf-8")
    _git(checkout, environment, "add", "wip.txt")
    _git(
        checkout, environment,
        "-c", "user.name=Native Fixture", "-c", "user.email=fixture@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-q", "-m", "unpushed wip",
    )
    wip_sha = _git(checkout, environment, "rev-parse", "HEAD")

    init_script = (
        "import json,sys;from pathlib import Path;"
        "from agent_worktrees import config as cfg,installer,launch_seed_contract,record_reporting,tracking;"
        "anchor,wt_root,checkout,wt_id,branch,mux_dir,copilot_exe,proj=sys.argv[1:9];"
        "assert launch_seed_contract.supports_posix_setup(installer.install_dir(),admission_only=True),"
        "f'Installed runtime at {installer.install_dir()} does not advertise POSIX native setup';"
        "pdir=cfg.project_dir(proj);pdir.mkdir(parents=True,exist_ok=True);"
        "(pdir/'config.yaml').write_text(json.dumps({"
        "'repo_name':proj,'machine':'fixture','repos':{proj:{"
        "'anchor':anchor,'worktree_root':wt_root,'default_branch':'dev',"
        "'session_path':{'linux':[mux_dir]},'copilot_path':{'linux':copilot_exe},"
        "'session_env':{'BASH_ENV':''}"
        "}}}),encoding='utf-8');"
        "wdir=pdir/'worktrees';wdir.mkdir(parents=True,exist_ok=True);"
        "rec=tracking.create_new_record(wt_id,branch,checkout,proj,'fixture',cfg.detect_platform(),wdir);"
        "record_reporting.require_current_subject(rec,cfg.load_config(path=pdir/'config.yaml',project=proj));"
        "print(json.dumps({'record':str(rec.yaml_path),'project_dir':str(pdir)}))"
    )
    init_proc = run_caller_owned(
        [
            str(selected_python), "-I", "-B", "-X", "utf8",
            "-c", init_script,
            str(anchor), str(wt_root), str(checkout), worktree_id, branch,
            str(mux_directory), executable, project_name,
        ],
        env=environment, cwd=anchor, timeout=30, max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert init_proc.returncode == 0, init_proc.stdout + init_proc.stderr
    init_info = json.loads(init_proc.stdout)
    record_path = Path(init_info["record"])

    native_sid = str(uuid4())
    prompts = [
        "Fresh POSIX dehydration native seed",
        "pre-dehydration POSIX bridge turn",
        "post-dehydration POSIX bridge turn",
    ]
    event_file = copilot_home / "session-state" / native_sid / "events.jsonl"

    def messages() -> list[dict[str, Any]]:
        if not event_file.is_file():
            return []
        return [
            json.loads(line)
            for line in event_file.read_text(encoding="utf-8").splitlines(True)
            if line.endswith("\n")
        ]

    def running_brokers(attempts: set[Path]) -> list[tuple[Path, dict[str, Any]]]:
        found: list[tuple[Path, dict[str, Any]]] = []
        for candidate in sorted(attempts):
            for headed in candidate.glob("*/headed.json"):
                try:
                    data = json.loads(headed.read_text(encoding="utf-8"))
                except (FileNotFoundError, PermissionError, json.JSONDecodeError):
                    continue
                if data.get("state") == "running":
                    found.append((headed, cast(dict[str, Any], data)))
        return found

    def diagnostic_snapshot(label: str) -> str:
        pane = query_mux("capture-pane", "-p", "-t", f"={target}")
        attempts = [str(p.relative_to(record_path.parent)) for p in record_path.parent.glob("launch-attempts/**/*")]
        cmd_tail = command_log.read_text(encoding="utf-8", errors="replace")[-4096:] if command_log.exists() else ""
        return "\n".join([
            f"[{label}] pane rc={pane.returncode}\n{pane.stdout[-4096:]}\n{pane.stderr[-1024:]}",
            f"[{label}] launch-attempts={json.dumps(attempts)}",
            f"[{label}] mux-commands:\n{cmd_tail}",
        ])

    active_state: dict[str, Any] | None = None
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    try:
        # --- LEG 1: Fresh native Copilot launch in private tmux + real Bridge turn ---
        fresh_proc = run_aw(
            "embody", "--worktree-id", worktree_id, "--recovery",
            "--fresh", "--seed", prompts[0],
            "--copilot-arg=--session-id", f"--copilot-arg={native_sid}",
            "--copilot-arg=--no-auto-update",
            "--copilot-arg=--disable-builtin-mcps",
            "--copilot-arg=--no-custom-instructions",
            "--copilot-arg=--no-color",
            "--copilot-arg=--no-ask-user",
            "--copilot-arg=--log-dir", f"--copilot-arg={tmp_path / 'logs-fresh'}",
            cwd=checkout,
            timeout=60,
        )
        assert fresh_proc.returncode == 0, fresh_proc.stdout + fresh_proc.stderr
        fresh_reply = _parse_json_stdout(fresh_proc.stdout)
        assert fresh_reply["ok"] is True and fresh_reply["created"] is True
        assert fresh_reply["launch_action"] == "create" and fresh_reply["session"] == target

        def _fresh_broker() -> dict[str, Any] | None:
            brokers = running_brokers(set(record_path.parent.glob("launch-attempts/*")))
            if not brokers:
                return None
            assert len(brokers) == 1, f"Fresh launch created multiple brokers: {brokers}"
            return brokers[0][1]

        fresh_state = _until(
            _fresh_broker,
            "Fresh native POSIX launch did not bind running broker",
            timeout=60,
            diagnostic=lambda: f"fresh_reply={json.dumps(fresh_reply)}\n" + diagnostic_snapshot("fresh"),
        )
        active_state = fresh_state
        assert fresh_state["session_id"] == native_sid
        assert pid_alive(fresh_state["child_pid"])

        _until(
            lambda: sum(e["type"] == "assistant.turn_end" for e in messages()) >= 1,
            "Fresh native POSIX session did not complete its initial seed turn",
            timeout=45,
            diagnostic=lambda: diagnostic_snapshot("fresh-turn"),
        )

        pane_info = query_mux("list-panes", "-t", f"={target}", "-F", "#{pane_id}")
        pane_ids = [line.strip() for line in pane_info.stdout.splitlines() if line.strip()]
        assert pane_info.returncode == 0 and len(pane_ids) == 1, f"{pane_info.stdout}{pane_info.stderr}"
        bind_proc = run_aw(
            "bind-session", "--worktree-id", worktree_id, "--session-id", native_sid,
            "--pane", pane_ids[0], "--pid", str(fresh_state["child_pid"]),
            cwd=checkout,
        )
        assert bind_proc.returncode == 0, bind_proc.stdout + bind_proc.stderr
        binding = _parse_json_stdout(bind_proc.stdout)
        assert binding["bound"] is True and binding["head_session"] == native_sid

        _bridge_prompt(
            fresh_state, native=native_sid, prompt=prompts[1], refused=False,
            environment=environment, cwd=checkout,
        )
        _until(
            lambda: sum(e["type"] == "assistant.turn_end" for e in messages()) >= 2,
            "Pre-dehydration Bridge turn did not persist to events.jsonl",
            timeout=30,
        )

        asyncio.run(_stop_native(fresh_state))
        _until(lambda: not pid_alive(fresh_state["child_pid"]), "Fresh Copilot child did not exit", timeout=30)
        _until(lambda: not pid_alive(fresh_state["pid"]), "Fresh session host did not exit", timeout=30)
        if query_mux("has-session", "-t", f"={target}").returncode == 0:
            query_mux("kill-session", "-t", f"={target}")
        _until(
            lambda: query_mux("has-session", "-t", f"={target}").returncode != 0,
            "Private tmux session did not close before dehydration",
            timeout=15,
        )
        _until(
            lambda: checkout_retirement_blocker(str(checkout)) is None,
            "Post-exit pane wrapper callbacks did not release checkout before dehydration",
            timeout=30,
            diagnostic=lambda: f"blocker={checkout_retirement_blocker(str(checkout))}",
        )
        active_state = None

        # --- REAL DEHYDRATION ---
        dehyd_proc = run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)
        assert dehyd_proc.returncode == 0, dehyd_proc.stdout + dehyd_proc.stderr
        dehyd_reply = _parse_json_stdout(dehyd_proc.stdout)
        assert dehyd_reply["state"] == "dehydrated"
        assert not checkout.exists(), "Dehydrate must remove the checkout directory"
        catalog_entry = wt_root / ".dehydrated" / f"{worktree_id}.json"
        assert catalog_entry.is_file(), "Dehydrate must persist the catalog entry"
        assert _git(anchor, environment, "rev-parse", branch) == wip_sha

        # Verify idempotent repeat dehydrate on an already-dehydrated worktree separately.
        idempotent_dehyd = run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)
        assert idempotent_dehyd.returncode == 0, idempotent_dehyd.stdout + idempotent_dehyd.stderr
        idempotent_reply = _parse_json_stdout(idempotent_dehyd.stdout)
        assert idempotent_reply.get("already") is True and idempotent_reply.get("state") == "dehydrated"

        # --- LEG 2: TWO CONCURRENT NATIVE RESUME CALLS + COMPETING DEHYDRATE ---
        pre_resume_attempts = set(record_path.parent.glob("launch-attempts/*"))
        barrier = threading.Barrier(3)

        def _resume_caller(tag: str) -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=15)
            return run_aw(
                "embody", "--worktree-id", worktree_id, "--recovery",
                "--copilot-arg=--no-auto-update",
                "--copilot-arg=--disable-builtin-mcps",
                "--copilot-arg=--no-custom-instructions",
                "--copilot-arg=--no-color",
                "--copilot-arg=--no-ask-user",
                "--copilot-arg=--log-dir", f"--copilot-arg={tmp_path / f'logs-resume-{tag}'}",
                cwd=anchor,
                timeout=90,
            )

        def _competing_dehydrate() -> subprocess.CompletedProcess[str]:
            barrier.wait(timeout=15)
            # Wait until a resume caller actually enters the hydration/launch boundary so
            # dehydration is guaranteed to contend with live entry rather than finishing early.
            entered_window = False
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if (
                    checkout.exists()
                    or not catalog_entry.exists()
                    or (set(record_path.parent.glob("launch-attempts/*")) - pre_resume_attempts)
                    or query_mux("has-session", "-t", f"={target}").returncode == 0
                ):
                    entered_window = True
                    break
                time.sleep(0.01)
            assert entered_window, "Resume callers did not enter the hydration/launch window within 30s"
            return run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)

        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_a = pool.submit(_resume_caller, "a")
            fut_b = pool.submit(_resume_caller, "b")
            fut_d = pool.submit(_competing_dehydrate)
            proc_a = fut_a.result(timeout=120)
            proc_b = fut_b.result(timeout=120)
            proc_d = fut_d.result(timeout=120)

        assert checkout.is_dir(), "Concurrent resume must rehydrate the checkout"
        assert not catalog_entry.exists(), "Catalog entry must be retired after verified rehydration"
        assert _git(checkout, environment, "rev-parse", "HEAD") == wip_sha
        assert (checkout / "wip.txt").read_text(encoding="utf-8") == "unpushed wip payload\n"

        parsed_resumes: list[tuple[int, dict[str, Any]]] = []
        for label, proc in (("A", proc_a), ("B", proc_b)):
            assert proc.stdout.strip(), f"Resume caller {label} produced no JSON: {proc.stderr}"
            parsed_resumes.append((proc.returncode, _parse_json_stdout(proc.stdout)))

        created_callers = [
            reply for rc, reply in parsed_resumes
            if rc == 0 and reply.get("ok") is True and reply.get("created") is True
        ]
        reused_callers = [
            reply for rc, reply in parsed_resumes
            if rc == 0 and reply.get("ok") is True and reply.get("created") is False
        ]
        refused_callers = [(rc, reply) for rc, reply in parsed_resumes if rc != 0]
        assert len(created_callers) == 1, f"Expected strictly 1 creator; got {parsed_resumes}"
        assert len(reused_callers) + len(refused_callers) == 1, (
            f"Second concurrent resume caller must reuse or cleanly refuse: {parsed_resumes}"
        )
        creator = created_callers[0]
        assert creator["launch_action"] == "resume"
        assert creator["resume_session"] == native_sid
        assert creator["session"] == target
        if reused_callers:
            assert reused_callers[0]["launch_action"] == "reuse"
            assert reused_callers[0]["session"] == target
        else:
            refused_rc, refused_reply = refused_callers[0]
            assert refused_rc == 3, f"Expected exit code 3, got {refused_rc}: {refused_reply}"
            assert refused_reply.get("ok") is False
            assert refused_reply.get("created") in (None, False)
            assert refused_reply.get("launch_action") in (None, "not-started")
            reason = str(refused_reply.get("reason") or "")
            code = str(refused_reply.get("code") or "")
            err_lower = str(refused_reply.get("error") or "").lower()
            is_hydration_fence = reason == "checkout-dehydrated" and code in {"busy", "entry-pending"}
            is_admission_fence = any(
                token in err_lower
                for token in ("busy", "in progress", "already launching", "admission", "launch lock", "concurrent")
            )
            assert is_hydration_fence or is_admission_fence, (
                f"Unexpected non-contention refusal: {refused_reply}"
            )

        dehyd_race = _parse_json_stdout(proc_d.stdout)
        expected_dehyd_refusal_codes = {
            "entry-pending", "live-session", "live-process", "busy",
            "pending-launch", "checkout-in-use", "missing-checkout",
        }
        assert proc_d.returncode == 1, (
            f"Competing dehydrate during active resume/hydration must refuse with exit code 1; "
            f"got {proc_d.returncode}: {dehyd_race}"
        )
        assert dehyd_race.get("complete") is False
        assert dehyd_race.get("code") in expected_dehyd_refusal_codes, (
            f"Unexpected competing dehydrate refusal code: {dehyd_race}"
        )

        def _resumed_broker() -> dict[str, Any] | None:
            new_attempts = set(record_path.parent.glob("launch-attempts/*")) - pre_resume_attempts
            brokers = running_brokers(new_attempts)
            if not brokers:
                return None
            assert len(brokers) == 1, f"Concurrent resume spawned duplicate brokers: {brokers}"
            return brokers[0][1]

        resumed_state = _until(
            _resumed_broker,
            "Resumed native POSIX launch did not bind running broker",
            timeout=60,
            diagnostic=lambda: f"resumes={json.dumps(parsed_resumes)}\n" + diagnostic_snapshot("resume"),
        )
        active_state = resumed_state

        def _resumed_backend_receipts() -> list[tuple[Path, dict[str, Any]]] | None:
            attempts = set(record_path.parent.glob("launch-attempts/*")) - pre_resume_attempts
            found = [
                receipt for attempt_dir in attempts
                if (receipt := _backend_execution(attempt_dir)) is not None
            ]
            return found or None

        backend_receipts = _until(
            _resumed_backend_receipts,
            "Resumed native POSIX launch did not publish a backend-command execution receipt",
            timeout=15,
            diagnostic=lambda: diagnostic_snapshot("resume-receipts"),
        )
        assert len(backend_receipts) == 1, (
            f"Expected strictly 1 backend-command execution receipt; got {len(backend_receipts)}"
        )

        panes = query_mux("list-panes", "-t", f"={target}", "-F", "#{pane_id}|#{pane_pid}")
        assert panes.returncode == 0, panes.stderr
        pane_lines = [line for line in panes.stdout.splitlines() if line.strip()]
        assert len(pane_lines) == 1, f"Expected strictly 1 tmux pane; got {pane_lines}"

        assert resumed_state["session_id"] == native_sid
        assert resumed_state["child_pid"] != fresh_state["child_pid"]
        assert pid_alive(resumed_state["child_pid"])

        live_dehyd = run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)
        assert live_dehyd.returncode != 0, f"Live resumed checkout must refuse dehydrate: {live_dehyd.stdout}"
        live_dehyd_reply = _parse_json_stdout(live_dehyd.stdout)
        assert live_dehyd_reply.get("complete") is False
        # POSIX execute_headed intentionally retains launch_admission.guard across
        # the headed session lifetime, so live dehydrate may refuse with "busy"
        # before reaching mux/process checks.
        assert live_dehyd_reply.get("code") in {"busy", "live-session", "live-process", "checkout-in-use"}
        assert checkout.is_dir()

        _bridge_prompt(
            resumed_state, native=native_sid, prompt=prompts[2], refused=False,
            environment=environment, cwd=checkout,
        )
        _until(
            lambda: sum(e["type"] == "assistant.turn_end" for e in messages()) >= 3,
            "Post-dehydration Bridge turn did not persist to the same events.jsonl",
            timeout=30,
        )
        observed_user_prompts = [
            e["data"]["content"] for e in messages() if e["type"] == "user.message"
        ]
        assert observed_user_prompts == prompts, (
            f"Expected all 3 prompts in single durable session {native_sid}; got {observed_user_prompts}"
        )

        print(json.dumps({
            "platform": "linux-posix",
            "mux": "tmux",
            "native_session_id": native_sid,
            "fresh_child_pid": fresh_state["child_pid"],
            "resumed_child_pid": resumed_state["child_pid"],
            "wip_sha": wip_sha,
            "resume_callers": parsed_resumes,
            "competing_dehydrate_rc": proc_d.returncode,
            "competing_dehydrate_code": dehyd_race.get("code") or ("already" if dehyd_race.get("already") else None),
            "live_dehydrate_code": live_dehyd_reply.get("code"),
            "backend_execution_receipts": len(backend_receipts),
            "mux_panes": len(pane_lines),
            "continuous_user_prompts": len(observed_user_prompts),
        }, indent=2), flush=True)
    finally:
        if active_state is not None:
            if pid_alive(active_state["child_pid"]):
                try:
                    asyncio.run(_stop_native(active_state))
                except Exception:
                    pass
            deadline = time.monotonic() + 15
            while (
                pid_alive(active_state["child_pid"]) or pid_alive(active_state["pid"])
            ) and time.monotonic() < deadline:
                time.sleep(0.1)
        if query_mux("has-session", "-t", f"={target}").returncode == 0:
            query_mux("kill-session", "-t", f"={target}")
            mux_deadline = time.monotonic() + 10
            while query_mux("has-session", "-t", f"={target}").returncode == 0 and time.monotonic() < mux_deadline:
                time.sleep(0.1)
        if checkout.is_dir():
            settle_deadline = time.monotonic() + 15
            while checkout_retirement_blocker(str(checkout)) is not None and time.monotonic() < settle_deadline:
                time.sleep(0.1)
        provider.shutdown()
        provider.server_close()
        # Leave project_state_dir (under disposable RUNNER_TEMP) intact until
        # run-plugin-tests.py's post-pytest daemon_instance_store.cleanup() finishes
        # verifying launch-attempts/*/runtime directories.
        shutil.rmtree(mux_root, ignore_errors=True)
