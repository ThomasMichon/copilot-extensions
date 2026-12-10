"""Tests for V2-6b concrete ``agent-bridge`` HTTP and ``agent-worktrees`` adapters and runtime wiring."""

from __future__ import annotations

import http.server
import json
import subprocess
import threading
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch.core_v2 import (
    BridgeAdapterError,
    HttpKeyedBridgeClient,
    TaskStatusV2,
    WorkspaceAdapterError,
    WorktreesWorkspaceAuthority,
    build_authorization_header,
    core_v2_enabled_from_env,
    create_supervisor_v2,
    resolve_bridge_config_dir,
    run_supervisor_v2_loop,
)


class _MiniBridgeState:
    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.lock = threading.Lock()
        self.sessions: dict[str, dict[str, Any]] = {}
        self.by_creation_key: dict[str, str] = {}
        self.turns: dict[str, list[str]] = {}
        self.requests: list[tuple[str, str]] = []
        self.seen_auth_headers: list[str] = []
        self.fail_get_status: int | None = None
        self.create_delay_s = 0.0
        self._seq = 0

    def create_atomic(self, body: dict[str, Any]) -> dict[str, Any]:
        creation_key = str(body.get("creation_key") or "")
        caller_id = str(body.get("caller_id") or "")
        agent = body.get("agent")
        prompt = body.get("creation_prompt")
        with self.lock:
            if creation_key and creation_key in self.by_creation_key:
                existing_sid = self.by_creation_key[creation_key]
                existing = self.sessions.get(existing_sid)
                if existing is not None and existing.get("status") != "ended":
                    return existing
            if self.create_delay_s > 0.0:
                import time as _t

                _t.sleep(self.create_delay_s)
            self._seq += 1
            sid = f"br-{self._seq}"
            sess = {
                "session_id": sid,
                "name": sid,
                "status": "running" if prompt else "idle",
                "caller_id": caller_id or None,
                "creation_key": creation_key or None,
                "agent_name": agent,
                "worktree_id": body.get("worktree_id"),
                "turn_count": 1 if prompt else 0,
            }
            self.sessions[sid] = sess
            if creation_key:
                self.by_creation_key[creation_key] = sid
            self.turns[sid] = [str(prompt)] if prompt else []
            return sess


def _start_mini_bridge(state: _MiniBridgeState) -> tuple[http.server.ThreadingHTTPServer, str]:
    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return None

        def _send_json(self, code: int, payload: Any | None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if payload is not None:
                self.wfile.write(json.dumps(payload).encode("utf-8"))

        def _check_auth(self) -> bool:
            hdr = self.headers.get("Authorization", "")
            state.seen_auth_headers.append(hdr)
            expected = build_authorization_header(state.expected_token)
            if hdr != expected:
                self._send_json(401, {"detail": "unauthorized"})
                return False
            return True

        def _read_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            parsed = json.loads(self.rfile.read(length).decode("utf-8"))
            return dict(parsed) if isinstance(parsed, dict) else {}

        def do_GET(self) -> None:  # noqa: N802
            state.requests.append(("GET", self.path))
            if not self._check_auth():
                return
            if self.path == "/api/v1/sessions":
                self._send_json(200, {"sessions": list(state.sessions.values())})
                return
            if self.path.startswith("/api/v1/sessions/"):
                if state.fail_get_status is not None:
                    self._send_json(state.fail_get_status, {"detail": "injected error"})
                    return
                sid = urllib.parse.unquote(self.path.split("/api/v1/sessions/", 1)[1])
                sess = state.sessions.get(sid)
                if sess is None:
                    self._send_json(404, {"detail": "not found"})
                    return
                self._send_json(200, sess)
                return
            self._send_json(404, {"detail": "unknown"})

        def do_POST(self) -> None:  # noqa: N802
            state.requests.append(("POST", self.path))
            if not self._check_auth():
                return
            body = self._read_body()
            if self.path == "/api/v1/sessions":
                sess = state.create_atomic(body)
                self._send_json(201, sess)
                return
            self._send_json(404, {"detail": "unknown"})

        def do_DELETE(self) -> None:  # noqa: N802
            state.requests.append(("DELETE", self.path))
            if not self._check_auth():
                return
            base_path = self.path.split("?", 1)[0]
            if base_path.startswith("/api/v1/sessions/"):
                sid = urllib.parse.unquote(base_path.split("/api/v1/sessions/", 1)[1])
                if sid not in state.sessions:
                    self._send_json(404, {"detail": "not found"})
                    return
                state.sessions.pop(sid, None)
                self._send_json(204, None)
                return
            self._send_json(404, {"detail": "unknown"})

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_authorization_header_integrity_discovery_and_http_bridge_adapter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import concurrent.futures

    # Regression guard verifying the constructed Authorization header value is never masked.
    tok = "tok-v2-6b-secret-check"
    hdr = build_authorization_header(tok)
    assert hdr.startswith("B") and hdr.endswith(tok)
    assert "*" not in hdr
    assert len(hdr) == 7 + len(tok)

    # R1 #1: Non-default discovery honors explicit config_dir, AGENT_BRIDGE_CONFIG_DIR override,
    # and COPILOT_EXTENSIONS_CONTEXT scoped peer resolution!
    explicit_dir = tmp_path / "explicit-bridge"
    assert resolve_bridge_config_dir(explicit_dir) == explicit_dir
    env_dir = tmp_path / "env-bridge"
    assert resolve_bridge_config_dir(environ={"AGENT_BRIDGE_CONFIG_DIR": str(env_dir)}) == env_dir
    scoped_dir = tmp_path / "scoped-bridge"
    monkeypatch.setattr(
        "agent_dispatch.peer_launch._resolve_peer",
        lambda *_a, **_kw: ({}, {"AGENT_BRIDGE_CONFIG_DIR": str(scoped_dir)}, Path("python")),
    )
    assert (
        resolve_bridge_config_dir(environ={"COPILOT_EXTENSIONS_CONTEXT": "/receipt.json"})
        == scoped_dir
    )

    state = _MiniBridgeState(tok)
    server, base_url = _start_mini_bridge(state)
    try:
        client = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)

        # R1 #3: Anonymous session (target=None) with worktree_id is refused before launching!
        with pytest.raises(ValueError, match="worktree_id"):
            client.ensure_session(
                dedup_key="dispatch:anon:attempt:1",
                target=None,
                worktree_id="wt-anon",
                prompt="must not launch in cwd",
                task_id="anon",
            )
        assert state.requests == []

        # R1 #2: Overlapping concurrent creation + delayed retry after fast completion converge
        # on ONE session and ONE prompt via atomic creation_key + creation_prompt!
        state.create_delay_s = 0.05
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(
                client.ensure_session,
                dedup_key="dispatch:t1:attempt:1",
                target="worker-a",
                worktree_id="wt-1",
                prompt="implement feature",
                task_id="t1",
            )
            f2 = pool.submit(
                client.ensure_session,
                dedup_key="dispatch:t1:attempt:1",
                target="worker-a",
                worktree_id="wt-1",
                prompt="implement feature",
                task_id="t1",
            )
            ref1, ref2 = f1.result(), f2.result()
        state.create_delay_s = 0.0
        assert ref1.session_id == ref2.session_id == "br-1"
        assert ref1.worktree_id == "wt-1"
        assert state.turns["br-1"] == ["implement feature"]
        # Simulate fast completion (status becomes idle) then a delayed retry: still 1 turn!
        state.sessions["br-1"]["status"] = "idle"
        ref3 = client.ensure_session(
            dedup_key="dispatch:t1:attempt:1",
            target="worker-a",
            worktree_id="wt-1",
            prompt="implement feature",
            task_id="t1",
        )
        assert ref3.session_id == "br-1"
        assert state.turns["br-1"] == ["implement feature"]
        assert state.seen_auth_headers and all("*" not in h for h in state.seen_auth_headers)

        # 2. get_session_status returns live status, None on 404, raises on 503 outage!
        st = client.get_session_status("br-1")
        assert st is not None and st.session_id == "br-1" and st.state == "idle"
        assert client.get_session_status("missing-sid") is None
        state.fail_get_status = 503
        with pytest.raises(BridgeAdapterError, match="503"):
            client.get_session_status("br-1")
        state.fail_get_status = None

        # 3. stop_session_by_dedup_key locates and deletes sessions by caller_id!
        client.ensure_session(
            dedup_key="dispatch:t2:attempt:1",
            target="worker-a",
            worktree_id="wt-2",
            prompt="second task",
            task_id="t2",
        )
        assert client.stop_session_by_dedup_key(
            "dispatch:t2:attempt:1", stop_dedup_key="stop-t2"
        ) is True
        assert "br-2" not in state.sessions

        # 4. stop_session is idempotent (succeeds on live and on already-absent 404)!
        client.stop_session("br-1", dedup_key="stop-t1")
        assert "br-1" not in state.sessions
        client.stop_session("br-1", dedup_key="stop-t1")
    finally:
        server.shutdown()
        server.server_close()


def test_worktrees_workspace_authority_project_mapping_finalize_contract_and_keyed_lookup() -> None:
    seen_argvs: list[list[str]] = []
    worktrees: dict[str, dict[str, Any]] = {}
    key_index: dict[tuple[str, str], str] = {}
    refuse_finalize_ids: set[str] = set()

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        seen_argvs.append(cmd)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "version": 1,
                    "repos": [
                        {
                            "name": "my-project",
                            "class": "worktree",
                            "remote": "https://github.com/org/repo.git",
                        }
                    ],
                }),
                "",
            )
        if "create" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            # R1 #4: -p MUST receive the registered project name (no slashes)!
            assert "/" not in proj and proj == "my-project"
            ck = cmd[cmd.index("--creation-key") + 1]
            if (proj, ck) in key_index:
                wt_id = key_index[(proj, ck)]
                out = f"Reusing worktree...\n{json.dumps({'version': 1, 'worktree': {'id': wt_id}})}"
                return subprocess.CompletedProcess(cmd, 0, out, "")
            wt_id = f"wt-{len(worktrees) + 1}"
            # Real list schema does NOT carry creation_key.
            worktrees[wt_id] = {"id": wt_id, "status": "active", "project": proj}
            key_index[(proj, ck)] = wt_id
            out = f"Creating worktree...\n{json.dumps({'version': 1, 'worktree': {'id': wt_id}})}"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if "finalize" in cmd:
            # R1 #5 & #6: MUST include -p <project> and NEVER pass --abandon or --dispatch-task-id!
            assert "-p" in cmd and cmd[cmd.index("-p") + 1] == "my-project"
            assert "--abandon" not in cmd
            assert "--dispatch-task-id" not in cmd
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if wt_id not in worktrees:
                return subprocess.CompletedProcess(cmd, 1, "", f"worktree not found: {wt_id}")
            if wt_id in refuse_finalize_ids:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"success": False, "error": "unmerged_commits"}),
                    "refused: unmerged commits",
                )
            worktrees[wt_id]["status"] = "finalized"
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected command")

    # Without keyed_lookup: release_workspace_by_dedup_key returns False (retains obligation)!
    auth_no_lookup = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)
    wt1 = auth_no_lookup.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    wt1_retry = auth_no_lookup.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    assert wt1 == wt1_retry == "wt-1"
    assert auth_no_lookup.release_workspace_by_dedup_key("dk-1", task_id="t1", repo="org/repo") is False
    assert worktrees["wt-1"]["status"] == "active"

    # Safe finalize refusal returns False (retaining cleanup record); once safe, returns True!
    refuse_finalize_ids.add("wt-1")
    assert auth_no_lookup.release_workspace("wt-1", task_id="t1", repo="org/repo") is False
    refuse_finalize_ids.discard("wt-1")
    assert auth_no_lookup.release_workspace("wt-1", task_id="t1", repo="org/repo") is True
    assert auth_no_lookup.release_workspace("wt-gone", task_id="t1", repo="org/repo") is True

    # R1 #7: With owner-supported keyed_lookup, resolves and finalizes matching worktree!
    auth_with_lookup = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=_runner,
        keyed_lookup=lambda proj, dk: key_index.get((proj, dk)),
    )
    wt2 = auth_with_lookup.ensure_workspace(repo="org/repo", task_id="t2", dedup_key="dk-2")
    assert wt2 == "wt-2"
    assert auth_with_lookup.release_workspace_by_dedup_key("dk-2", task_id="t2", repo="org/repo") is True
    assert worktrees["wt-2"]["status"] == "finalized"
    # Inconclusive lookup (returns None) retains obligation (False)!
    assert auth_with_lookup.release_workspace_by_dedup_key("dk-unknown", task_id="t9", repo="org/repo") is False

    # Missing repo/project fails explicitly instead of falling back to CWD!
    with pytest.raises(WorkspaceAdapterError, match="without an owning repo/project"):
        auth_no_lookup.release_workspace("wt-1", task_id="t1", repo=None)

    # Unregistered slash repo fails cleanly instead of passing slash to -p!
    failing_auth = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=lambda argv, _t: subprocess.CompletedProcess(
            list(argv), 0, json.dumps({"repos": []}), ""
        ),
    )
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        failing_auth.ensure_workspace(repo="unknown/repo", task_id="t3", dedup_key="dk-3")


def test_runtime_wiring_env_bounded_memory_and_full_supervisor_v2_loop(tmp_path: Path) -> None:
    assert core_v2_enabled_from_env({}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "0"}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "1"}) is True
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "true"}) is True

    tok = "loop-secret-token"
    state = _MiniBridgeState(tok)
    server, base_url = _start_mini_bridge(state)
    worktrees: dict[str, dict[str, Any]] = {}
    finalize_projects: list[str] = []

    def _wt_runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "repos": [{"name": "my-project", "remote": "https://github.com/org/repo.git"}]
                }),
                "",
            )
        if "create" in cmd:
            wt_id = f"wt-loop-{len(worktrees) + 1}"
            worktrees[wt_id] = {"id": wt_id, "status": "active"}
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"worktree": {"id": wt_id}}), ""
            )
        if "finalize" in cmd:
            finalize_projects.append(cmd[cmd.index("-p") + 1])
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            worktrees[wt_id]["status"] = "finalized"
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    store, sup = create_supervisor_v2(
        db_path=tmp_path / "dispatch.db",
        supervisor_id="sup-v2",
        repo="org/repo",
        target="worker-a",
        max_concurrent=2,
        lease_seconds=60.0,
        bridge_base_url=base_url,
        bridge_token=tok,
        workspaces=WorktreesWorkspaceAuthority(launch_prefix=["aw"], runner=_wt_runner),
    )
    try:
        t = store.create_task(
            repo="org/repo",
            prompt="run end-to-end",
            target="worker-a",
            now=100.0,
        ).task
        reports = run_supervisor_v2_loop(
            sup,
            poll_interval=0.05,
            max_cycles=1,
            sleep_fn=lambda _s: None,
            clock_fn=lambda: 100.0,
        )
        assert len(reports) == 1
        assert reports[0].dispatched == [t.id]
        att = store.active_attachment(t.id)
        assert att is not None
        assert att.bridge_session_id in state.sessions
        assert att.worktree_id is not None and worktrees[att.worktree_id]["status"] == "active"

        # Complete task -> next loop cycle ends bridge session and finalizes worktree with -p my-project!
        store.complete_task(t.id, worker="sup-v2", now=110.0)
        reports2 = run_supervisor_v2_loop(
            sup,
            poll_interval=0.05,
            max_cycles=1,
            sleep_fn=lambda _s: None,
            clock_fn=lambda: 115.0,
        )
        assert reports2[0].cleaned_attachments == [t.id]
        assert att.bridge_session_id not in state.sessions
        assert worktrees[att.worktree_id]["status"] == "finalized"
        assert finalize_projects == ["my-project"]
        done = store.get_task(t.id)
        assert done is not None and done.status is TaskStatusV2.COMPLETED

        # R1 #9: Continuous loop (max_cycles=None) retains ONLY the latest CycleReport (O(1) memory)!
        stop_ev = threading.Event()
        ticks = 0

        def _clock() -> float:
            nonlocal ticks
            ticks += 1
            if ticks >= 3:
                stop_ev.set()
            return 200.0 + ticks

        cont_reports = run_supervisor_v2_loop(
            sup,
            poll_interval=0.05,
            max_cycles=None,
            stop_event=stop_ev,
            clock_fn=_clock,
        )
        assert ticks >= 3
        assert len(cont_reports) == 1
    finally:
        store.close()
        server.shutdown()
        server.server_close()
