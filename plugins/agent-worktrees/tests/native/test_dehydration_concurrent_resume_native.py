"""Opt-in live native Windows PSMux + Bridge concurrent-resume qualification for checkout dehydration."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.server
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4

import pytest

from agent_procutil import no_window_kwargs
from agent_procutil.owned_process import run_caller_owned
from agent_remote_driver.session_host.osutil import pid_alive
from agent_worktrees.git_repository_environment import repository_identity_env

from test_headed_worktrees_copilot import (
    _backend_execution,
    _bridge_prompt,
    _control_native,
    _prepare_private_mux_adapter,
    _until,
)

pytestmark = [
    pytest.mark.timeout(240),
    pytest.mark.skipif(
        os.name != "nt" or os.environ.get("COPILOT_DRIVER_HEADED_MUX_E2E") != "1",
        reason="Explicitly select the isolated native Windows Copilot lane",
    ),
]


def _git(cwd: Path, env: dict[str, str], *args: str) -> str:
    git = shutil.which("git", path=env.get("PATH"))
    assert git, "Native dehydration qualification requires real git"
    result = run_caller_owned(
        [git, *args], cwd=cwd, env=repository_identity_env(env), timeout=30,
        max_stdout_bytes=65536, max_stderr_bytes=65536,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stdout}{result.stderr}"
    return str(result.stdout).strip()


def _parse_json_stdout(text: str) -> dict[str, Any]:
    stripped = text.strip()
    assert stripped, "Expected JSON stdout from native CLI"
    return cast(dict[str, Any], json.loads(stripped))


def test_native_dehydrated_concurrent_resume_preserves_session_identity_and_single_agent(
    tmp_path: Path,
) -> None:
    qualify_dehydration_concurrent_resume(tmp_path)


def qualify_dehydration_concurrent_resume(
    tmp_path: Path, *,
    worktrees_python: Path | None = None,
    worktrees_root: Path | None = None,
    worktrees_environment: dict[str, str] | None = None,
    manager_environment: dict[str, str] | None = None,
) -> None:
    """Prove real PSMux + Bridge + Copilot concurrent resume on a dehydrated worktree.

    Verifies against native owner receipts (not mocks):
    1. Fresh native Copilot launch in a private PSMux session + real Bridge turn.
    2. Clean process stop + real `agent-worktrees dehydrate` removing the checkout while
       preserving the local branch, unpushed WIP commit, and catalog entry.
    3. Two simultaneous native `embody --worktree-id` resume calls racing alongside a
       concurrent `dehydrate` call on the dehydrated worktree:
       - Checkout is rehydrated at the exact original path and WIP HEAD SHA.
       - Exactly one headed broker (`headed.json`), one `backend-command` execution
         receipt (`*.execution.json`), and one private PSMux pane are created.
       - The exact durable `session_id` survives dehydration and rehydration.
       - A live Bridge turn on the resumed agent succeeds on the same `session_id`,
         with all pre- and post-dehydration turns in one continuous `events.jsonl`.
       - A live `dehydrate` call against the resumed session refuses cleanly.
    """
    if TYPE_CHECKING:
        from tools.plugin_test_command_safety import private_mux_args
    else:
        from plugin_test_command_safety import private_mux_args

    base_env = worktrees_environment if worktrees_environment is not None else dict(os.environ)
    executable = base_env.get("COPILOT_NATIVE_TEST_EXECUTABLE") or os.environ.get("COPILOT_NATIVE_TEST_EXECUTABLE")
    binary = (
        base_env.get("PSMUX_TEST_BIN")
        or os.environ.get("PSMUX_TEST_BIN")
        or shutil.which("psmux.exe")
    )
    bridge_python = base_env.get("COPILOT_DRIVER_BRIDGE_PYTHON") or os.environ.get("COPILOT_DRIVER_BRIDGE_PYTHON")
    if worktrees_python is not None:
        worktrees_console = Path(worktrees_python).with_name("agent-worktrees.exe")
        selected_python = Path(worktrees_python)
    else:
        worktrees_console_env = base_env.get("AGENT_WORKTREES_NATIVE_CONSOLE")
        worktrees_console = (
            Path(worktrees_console_env)
            if worktrees_console_env
            else Path(sys.executable).with_name("agent-worktrees.exe")
        )
        selected_python = worktrees_console.with_name("python.exe")
    assert executable and Path(executable).is_absolute() and Path(executable).is_file(), (
        "Set COPILOT_NATIVE_TEST_EXECUTABLE to native copilot.exe"
    )
    assert binary and Path(binary).is_file(), "Set PSMUX_TEST_BIN or put psmux.exe on PATH"
    assert bridge_python and Path(bridge_python).is_file(), (
        "Set COPILOT_DRIVER_BRIDGE_PYTHON to installed agent-bridge python.exe"
    )
    assert worktrees_console.is_file(), (
        f"Installed agent-worktrees.exe not found at {worktrees_console}; set AGENT_WORKTREES_NATIVE_CONSOLE"
    )

    profile = tmp_path / "profile"
    home = profile / ".copilot"
    temporary = tmp_path / "temp"
    local_app_data = tmp_path / "local-app-data"
    mux_data = profile / ".psmux"
    for directory in (profile, home, temporary, local_app_data, mux_data):
        directory.mkdir(parents=True, exist_ok=True)
    # Opt the isolated fixture profile into the new Worktrees app footprint only when
    # invoked via an installed ~/.copilot-extensions/apps/agent-worktrees slot.
    if worktrees_root is None and ".copilot-extensions" in worktrees_console.parts:
        footprint_dir = profile / ".copilot-extensions"
        footprint_dir.mkdir(parents=True, exist_ok=True)
        (footprint_dir / "install-footprint").write_text("new\n", encoding="utf-8")
    (profile / ".psmux.conf").write_text("set -g warm off\n", encoding="utf-8")
    # Stage the real pane-wrapper scripts into both profile/.agent-worktrees/bin and a
    # minimal WORKTREE_MANAGER_ROOT slot so _usable_worktree_manager_launcher_dir()
    # enables the headed SessionHost broker on seedless embody resume without running
    # a full Worktree Manager bootstrap.
    source_bin = Path(__file__).resolve().parents[4] / "worktree-manager" / "bin"
    pane_bin = profile / ".agent-worktrees" / "bin"
    pane_bin.mkdir(parents=True, exist_ok=True)
    for script_name in ("pane-wrapper.ps1", "pane-launch.ps1", "pane-args.ps1"):
        shutil.copyfile(source_bin / script_name, pane_bin / script_name)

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
    for script_name in ("pane-wrapper.ps1", "pane-launch.ps1", "pane-args.ps1"):
        shutil.copyfile(source_bin / script_name, wm_payload_bin / script_name)
    venv_proc = run_caller_owned(
        [str(selected_python), "-I", "-m", "venv", "--without-pip", str(wm_slot / ".venv")],
        cwd=tmp_path, timeout=60, max_stdout_bytes=8192, max_stderr_bytes=8192,
    )
    assert venv_proc.returncode == 0, venv_proc.stdout + venv_proc.stderr

    project_name = "native-dehyd"
    worktree_id = "dehyd-live-" + uuid4().hex[:12]
    branch = f"worktree/{worktree_id}"
    target = "wt-" + worktree_id

    anchor = tmp_path / "anchor"
    wt_root = tmp_path / "worktrees"
    checkout = wt_root / worktree_id
    anchor.mkdir()
    wt_root.mkdir()
    (home / "config.json").write_text(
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
                "id": "dehyd-fixture",
                "object": "chat.completion.chunk",
                "model": "gpt-4.1",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "DEHYD-OK"},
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
            "PYTHONPATH", "GH_TOKEN", "GITHUB_TOKEN", "GITHUB_API_TOKEN",
            "TMUX", "TMUX_PANE", "PSMUX_PANE", "PSMUX_SESSION",
            "PSMUX_TARGET_SESSION", "PSMUX_SESSION_NAME", "PSMUX_DEFAULT_SESSION",
            "PSMUX_CLAUDE_TEAMMATE_MODE", "WT_SESSION", "TERM_PROGRAM",
        }
    }
    environment = repository_identity_env(environment)
    environment.update(
        COPILOT_EXTENSIONS_TEST_CONTAINED="1",
        COPILOT_DRIVER_BRIDGE_PYTHON=bridge_python,
        COPILOT_HOME=str(home),
        COPILOT_OFFLINE="true",
        COPILOT_PROVIDER_TYPE="openai",
        COPILOT_PROVIDER_BASE_URL=f"http://127.0.0.1:{provider.server_port}",
        COPILOT_PROVIDER_MODEL_ID="gpt-4.1",
        COPILOT_MODEL="gpt-4.1",
        USE_TGREP="false",
        HOME=str(profile),
        USERPROFILE=str(profile),
        PSMUX_DATA_DIR=str(mux_data),
        PSMUX_CONFIG_FILE=os.devnull,
        PSMUX_NO_WARM="1",
        PSMUX_SERVER_DEBUG="1",
        WORKTREE_PANE_MIN_RUNTIME="0",
        WORKTREE_PANE_WAIT_TIMEOUT="0",
        WORKTREE_SETUP_LOG=str(temporary / "native-phase.log"),
        LOCALAPPDATA=str(local_app_data),
        TEMP=str(temporary),
        TMP=str(temporary),
    )
    if worktrees_root is None:
        environment["AGENT_HOME"] = str(profile)
    environment["WORKTREE_MANAGER_ROOT"] = str(wm_root)
    environment.update(manager_environment or {})

    mux_directory, namespace_file = _prepare_private_mux_adapter(
        tmp_path, binary=binary, manager_target=target, environment=environment,
    )
    namespace = private_mux_args(tmp_path)
    namespace_file.write_text(namespace[1], encoding="utf-8")
    environment["COPILOT_DRIVER_PSMUX_NAMESPACE"] = namespace[1]
    environment["PATH"] = os.pathsep.join((str(mux_directory), environment.get("PATH", "")))

    def query_mux(action: str, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [binary, *namespace, action, *arguments],
            env=environment, cwd=profile, capture_output=True, text=True,
            encoding="utf-8", timeout=10, **no_window_kwargs(),
        )

    def run_aw(*args: str, cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        # Run under the outer fixture-lifetime owner (daemon_test_lifecycle) instead of
        # run_caller_owned so detached private mux/Copilot descendants outlive the embody CLI call.
        return subprocess.run(
            [str(worktrees_console), "--project", project_name, *args],
            env=environment, cwd=cwd or anchor, capture_output=True, text=True,
            encoding="utf-8", timeout=timeout, **no_window_kwargs(),
        )

    # Create real Git anchor + real linked managed worktree with an unpushed WIP commit.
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

    # Initialize isolated project config and tracking record using the selected worktrees Python.
    init_script = (
        "import json,sys;from pathlib import Path;"
        "from agent_worktrees import config as cfg,record_reporting,tracking;"
        "anchor,wt_root,checkout,wt_id,branch,mux_dir,copilot_exe,proj=sys.argv[1:9];"
        "pdir=cfg.project_dir(proj);pdir.mkdir(parents=True,exist_ok=True);"
        "(pdir/'config.yaml').write_text(json.dumps({"
        "'repo_name':proj,'machine':'fixture','repos':{proj:{"
        "'anchor':anchor,'worktree_root':wt_root,'default_branch':'dev',"
        "'session_path':{'windows':[mux_dir]},'copilot_path':{'windows':copilot_exe}"
        "}}}),encoding='utf-8');"
        "wdir=pdir/'worktrees';wdir.mkdir(parents=True,exist_ok=True);"
        "rec=tracking.create_new_record(wt_id,branch,checkout,proj,'fixture',cfg.detect_platform(),wdir);"
        "record_reporting.require_current_subject(rec,cfg.load_config(path=pdir/'config.yaml',project=proj));"
        "print(json.dumps(str(rec.yaml_path)))"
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
    record_path = Path(json.loads(init_proc.stdout))

    native_sid = str(uuid4())
    prompts = [
        "Fresh dehydration native seed",
        "pre-dehydration bridge turn",
        "post-dehydration bridge turn",
    ]
    event_file = home / "session-state" / native_sid / "events.jsonl"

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
        pane = query_mux("capture-pane", "-p", "-t", target)
        attempts = [str(p.relative_to(record_path.parent)) for p in record_path.parent.glob("launch-attempts/**/*")]
        logs = [
            f"--- {p.name} ---\n" + p.read_text(encoding="utf-8", errors="replace")[-4096:]
            for p in (
                *(temporary / "worktree-setup-logs").glob("setup-*.log"),
                *((temporary / "native-phase.log",) if (temporary / "native-phase.log").exists() else ()),
                *((tmp_path / "mux-commands.txt",) if (tmp_path / "mux-commands.txt").exists() else ()),
                *mux_data.glob("*.log"),
            )
        ]
        return "\n".join([
            f"[{label}] pane rc={pane.returncode}\n{pane.stdout[-4096:]}\n{pane.stderr[-1024:]}",
            f"[{label}] launch-attempts={json.dumps(attempts)}",
            *logs,
        ])

    active_state: dict[str, Any] | None = None
    provider_thread = threading.Thread(target=provider.serve_forever, daemon=True)
    provider_thread.start()
    try:
        # --- LEG 1: Fresh native Copilot launch in private PSMux + real Bridge turn ---
        fresh_args = [
            "embody", "--worktree-id", worktree_id, "--recovery",
            "--fresh", "--seed", prompts[0],
            "--copilot-arg=--session-id", f"--copilot-arg={native_sid}",
            "--copilot-arg=--no-auto-update",
            "--copilot-arg=--disable-builtin-mcps",
            "--copilot-arg=--no-custom-instructions",
            "--copilot-arg=--no-color",
            "--copilot-arg=--no-ask-user",
            "--copilot-arg=--log-dir", f"--copilot-arg={tmp_path / 'logs-fresh'}",
        ]
        fresh_proc = run_aw(*fresh_args, cwd=checkout, timeout=60)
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
            "Fresh native launch did not bind running broker",
            timeout=60,
            diagnostic=lambda: f"fresh_reply={json.dumps(fresh_reply)}\n" + diagnostic_snapshot("fresh"),
        )
        active_state = fresh_state
        assert fresh_state["session_id"] == native_sid
        assert pid_alive(fresh_state["child_pid"])

        _until(
            lambda: sum(e["type"] == "assistant.turn_end" for e in messages()) >= 1,
            "Fresh native session did not complete its initial seed turn",
            timeout=45,
        )

        # Register durable head session on the worktree record (isolated fixture has no plugin hook).
        pane_info = query_mux("display-message", "-p", "-t", target, "#{pane_id}")
        assert pane_info.returncode == 0 and pane_info.stdout.strip(), pane_info.stderr
        pane_id = pane_info.stdout.strip()
        bind_proc = run_aw(
            "bind-session", "--worktree-id", worktree_id, "--session-id", native_sid,
            "--pane", pane_id, "--pid", str(fresh_state["child_pid"]),
            cwd=checkout,
        )
        assert bind_proc.returncode == 0, bind_proc.stdout + bind_proc.stderr
        binding = _parse_json_stdout(bind_proc.stdout)
        assert binding["bound"] is True and binding["head_session"] == native_sid

        # Real Bridge prompt BEFORE dehydration.
        _bridge_prompt(
            fresh_state, native=native_sid, prompt=prompts[1], refused=False,
            environment=environment, cwd=checkout,
        )
        _until(
            lambda: sum(e["type"] == "assistant.turn_end" for e in messages()) >= 2,
            "Pre-dehydration Bridge turn did not persist to events.jsonl",
            timeout=30,
        )

        # Cleanly stop the native agent and confirm mux session + process retirement.
        asyncio.run(
            _control_native(
                fresh_state, native=native_sid, environment=environment, cwd=checkout, stop=True,
            )
        )
        _until(lambda: not pid_alive(fresh_state["child_pid"]), "Fresh Copilot child did not exit", timeout=30)
        _until(lambda: not pid_alive(fresh_state["pid"]), "Fresh session host did not exit", timeout=30)
        if query_mux("has-session", "-t", target).returncode == 0:
            query_mux("kill-session", "-t", target)
        _until(
            lambda: query_mux("has-session", "-t", target).returncode == 1,
            "Private mux session did not close before dehydration",
            timeout=15,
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

        # --- LEG 2: TWO CONCURRENT NATIVE RESUME CALLS + CONCURRENT DEHYDRATE RACE ---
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
            # Slight delay so dehydration races directly into active hydration/entry admission.
            time.sleep(0.05)
            return run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)

        with ThreadPoolExecutor(max_workers=3) as pool:
            fut_a = pool.submit(_resume_caller, "a")
            fut_b = pool.submit(_resume_caller, "b")
            fut_d = pool.submit(_competing_dehydrate)
            proc_a = fut_a.result(timeout=120)
            proc_b = fut_b.result(timeout=120)
            proc_d = fut_d.result(timeout=120)

        # Verify checkout is hydrated with exact unpushed WIP commit and catalog retired.
        assert checkout.is_dir(), "Concurrent resume must rehydrate the checkout"
        assert not catalog_entry.exists(), "Catalog entry must be retired after verified rehydration"
        assert _git(checkout, environment, "rev-parse", "HEAD") == wip_sha
        assert (checkout / "wip.txt").read_text(encoding="utf-8") == "unpushed wip payload\n"

        # Parse native CLI receipts from both concurrent resume callers.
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
        refused_callers = [
            (rc, reply) for rc, reply in parsed_resumes if rc != 0
        ]
        assert len(created_callers) == 1, (
            f"Expected strictly 1 creator among concurrent resume callers; got: {parsed_resumes}"
        )
        assert len(reused_callers) + len(refused_callers) == 1, (
            f"Second concurrent resume caller must either reuse or cleanly refuse: {parsed_resumes}"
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
            assert refused_rc == 3, f"Expected admission fence exit code 3, got {refused_rc}: {refused_reply}"
            assert refused_reply.get("ok") is False
            assert refused_reply.get("created") in (None, False)
            assert refused_reply.get("launch_action") in (None, "not-started")
            reason = str(refused_reply.get("reason") or "")
            code = str(refused_reply.get("code") or "")
            err_lower = str(refused_reply.get("error") or "").lower()
            is_hydration_fence = (
                reason == "checkout-dehydrated" and code in {"busy", "entry-pending"}
            )
            is_admission_fence = any(
                token in err_lower
                for token in ("busy", "in progress", "already launching", "admission", "launch lock", "concurrent")
            )
            assert is_hydration_fence or is_admission_fence, (
                f"Unexpected non-contention refusal from concurrent resume caller: {refused_reply}"
            )

        # Competing dehydrate must NEVER remove the hydrated/live checkout: either it ran
        # before entry began (already dehydrated) or returned exit code 1 with an explicit
        # entry-pending / live-checkout / busy refusal code (never generic code="error").
        dehyd_race = _parse_json_stdout(proc_d.stdout)
        expected_dehyd_refusal_codes = {
            "entry-pending", "live-session", "live-process", "busy",
            "pending-launch", "checkout-in-use", "missing-checkout",
        }
        if proc_d.returncode == 0:
            assert dehyd_race.get("already") is True and dehyd_race.get("state") == "dehydrated", (
                f"Competing dehydrate unexpectedly removed live checkout: {dehyd_race}"
            )
        else:
            assert proc_d.returncode == 1, (
                f"Expected structured refusal exit code 1 from competing dehydrate; got {proc_d.returncode}: {dehyd_race}"
            )
            assert dehyd_race.get("complete") is False
            assert dehyd_race.get("code") in expected_dehyd_refusal_codes, (
                f"Unexpected competing dehydrate refusal code: {dehyd_race}"
            )

        # Verify strictly ONE running broker, ONE backend execution receipt, and ONE mux pane!
        def _resumed_broker() -> dict[str, Any] | None:
            new_attempts = set(record_path.parent.glob("launch-attempts/*")) - pre_resume_attempts
            brokers = running_brokers(new_attempts)
            if not brokers:
                return None
            assert len(brokers) == 1, f"Concurrent resume spawned duplicate brokers: {brokers}"
            return brokers[0][1]

        resumed_state = _until(
            _resumed_broker,
            "Resumed native launch did not bind running broker",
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
            "Resumed native launch did not publish a backend-command execution receipt",
            timeout=15,
            diagnostic=lambda: diagnostic_snapshot("resume-receipts"),
        )
        assert len(backend_receipts) == 1, (
            f"Expected strictly 1 backend-command execution receipt; got {len(backend_receipts)}"
        )

        panes = query_mux("list-panes", "-t", target, "-F", "#{pane_id}|#{pane_pid}")
        assert panes.returncode == 0, panes.stderr
        pane_lines = [line for line in panes.stdout.splitlines() if line.strip()]
        assert len(pane_lines) == 1, f"Expected strictly 1 mux pane; got {pane_lines}"

        # Verify EXACT durable session identity survived dehydration + rehydration!
        assert resumed_state["session_id"] == native_sid
        assert resumed_state["child_pid"] != fresh_state["child_pid"]
        assert pid_alive(resumed_state["child_pid"])

        # Prove a live dehydrate call against the resumed live session is refused!
        live_dehyd = run_aw("dehydrate", worktree_id, "--json", cwd=anchor, timeout=60)
        assert live_dehyd.returncode != 0, f"Live resumed checkout must refuse dehydrate: {live_dehyd.stdout}"
        live_dehyd_reply = _parse_json_stdout(live_dehyd.stdout)
        assert live_dehyd_reply.get("complete") is False
        assert live_dehyd_reply.get("code") in {"live-session", "live-process", "checkout-in-use"}
        assert checkout.is_dir()

        # Send a real Bridge prompt AFTER rehydration and prove continuous single-session history!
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
        if active_state is not None and pid_alive(active_state["child_pid"]):
            try:
                asyncio.run(
                    _control_native(
                        active_state, native=native_sid, environment=environment,
                        cwd=checkout if checkout.exists() else anchor, stop=True,
                    )
                )
            except Exception:
                pass
            deadline = time.monotonic() + 15
            while pid_alive(active_state["child_pid"]) and time.monotonic() < deadline:
                time.sleep(0.1)
        if query_mux("has-session", "-t", target).returncode == 0:
            query_mux("kill-session", "-t", target)
        provider.shutdown()
        provider.server_close()
