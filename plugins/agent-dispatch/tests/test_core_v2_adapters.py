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
    run_supervisor_v2_loop,
)


class _MiniBridgeState:
    def __init__(self, expected_token: str) -> None:
        self.expected_token = expected_token
        self.sessions: dict[str, dict[str, Any]] = {}
        self.turns: dict[str, list[dict[str, Any]]] = {}
        self.requests: list[tuple[str, str]] = []
        self.seen_auth_headers: list[str] = []
        self.fail_get_status: int | None = None
        self.fail_turn_409_once = False
        self._seq = 0

    def create_or_reuse(self, body: dict[str, Any]) -> dict[str, Any]:
        caller_id = str(body.get("caller_id") or "")
        agent = body.get("agent")
        if caller_id and not body.get("force_new"):
            for sess in self.sessions.values():
                if (
                    sess.get("caller_id") == caller_id
                    and sess.get("agent_name") == agent
                    and sess.get("status") != "ended"
                ):
                    return sess
        self._seq += 1
        sid = f"br-{self._seq}"
        sess = {
            "session_id": sid,
            "name": sid,
            "status": "idle",
            "caller_id": caller_id or None,
            "agent_name": agent,
            "worktree_id": body.get("worktree_id"),
            "turn_count": 0,
        }
        self.sessions[sid] = sess
        self.turns[sid] = []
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
                sess = state.create_or_reuse(body)
                self._send_json(201, sess)
                return
            if self.path.startswith("/api/v1/sessions/") and self.path.endswith("/turns"):
                sid = urllib.parse.unquote(
                    self.path[len("/api/v1/sessions/") : -len("/turns")]
                )
                target_sess = state.sessions.get(sid)
                if target_sess is None:
                    self._send_json(404, {"detail": "not found"})
                    return
                if state.fail_turn_409_once:
                    state.fail_turn_409_once = False
                    self._send_json(409, {"detail": "busy"})
                    return
                state.turns[sid].append(body)
                target_sess["turn_count"] = int(target_sess["turn_count"]) + 1
                target_sess["status"] = "running"
                self._send_json(200, {"turn_index": target_sess["turn_count"] - 1, "queued": False})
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


def test_authorization_header_integrity_and_http_bridge_adapter() -> None:
    # Regression guard verifying the constructed Authorization header value is never masked.
    tok = "tok-v2-6b-secret-check"
    hdr = build_authorization_header(tok)
    assert hdr.startswith("B") and hdr.endswith(tok)
    assert "*" not in hdr
    assert len(hdr) == 7 + len(tok)

    state = _MiniBridgeState(tok)
    server, base_url = _start_mini_bridge(state)
    try:
        client = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        # 1. Keyed ensure_session creates one session and sends turn 0 once; retry converges!
        ref1 = client.ensure_session(
            dedup_key="dispatch:t1:attempt:1",
            target="worker-a",
            worktree_id="wt-1",
            prompt="implement feature",
            task_id="t1",
        )
        ref2 = client.ensure_session(
            dedup_key="dispatch:t1:attempt:1",
            target="worker-a",
            worktree_id="wt-1",
            prompt="implement feature",
            task_id="t1",
        )
        assert ref1.session_id == ref2.session_id == "br-1"
        assert ref1.worktree_id == "wt-1"
        assert len(state.turns["br-1"]) == 1
        assert state.seen_auth_headers and all("*" not in h for h in state.seen_auth_headers)

        # 2. get_session_status returns live status, None on 404, raises on 503 outage!
        st = client.get_session_status("br-1")
        assert st is not None and st.session_id == "br-1" and st.state == "running"
        assert client.get_session_status("missing-sid") is None
        state.fail_get_status = 503
        with pytest.raises(BridgeAdapterError, match="503"):
            client.get_session_status("br-1")
        state.fail_get_status = None

        # 3. 409 on initial turn without any active turn raises BridgeAdapterError!
        state.fail_turn_409_once = True
        with pytest.raises(BridgeAdapterError, match="409"):
            client.ensure_session(
                dedup_key="dispatch:t2:attempt:1",
                target="worker-a",
                worktree_id="wt-2",
                prompt="should fail 409",
                task_id="t2",
            )

        # 4. stop_session_by_dedup_key locates and deletes sessions by caller_id!
        assert client.stop_session_by_dedup_key(
            "dispatch:t2:attempt:1", stop_dedup_key="stop-t2"
        ) is True
        assert "br-2" not in state.sessions

        # 5. stop_session is idempotent (succeeds on live and on already-absent 404)!
        client.stop_session("br-1", dedup_key="stop-t1")
        assert "br-1" not in state.sessions
        client.stop_session("br-1", dedup_key="stop-t1")
    finally:
        server.shutdown()
        server.server_close()


def test_worktrees_workspace_authority_idempotency_and_safety() -> None:
    seen_argvs: list[list[str]] = []
    worktrees: dict[str, dict[str, Any]] = {}
    refuse_finalize_ids: set[str] = set()

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        seen_argvs.append(cmd)
        if "create" in cmd:
            ck_idx = cmd.index("--creation-key")
            ck = cmd[ck_idx + 1]
            for wt_id, row in worktrees.items():
                if row["creation_key"] == ck:
                    out = f"Reusing worktree...\n{json.dumps({'version': 1, 'worktree': {'id': wt_id}})}"
                    return subprocess.CompletedProcess(cmd, 0, out, "")
            wt_id = f"wt-{len(worktrees) + 1}"
            worktrees[wt_id] = {"id": wt_id, "creation_key": ck, "status": "active"}
            out = f"Creating worktree...\n{json.dumps({'version': 1, 'worktree': {'id': wt_id}})}"
            return subprocess.CompletedProcess(cmd, 0, out, "")
        if "finalize" in cmd:
            # Deletion safety invariant: adapter NEVER passes --abandon!
            assert "--abandon" not in cmd
            wt_idx = cmd.index("--worktree-id")
            wt_id = cmd[wt_idx + 1]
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
        if "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"worktrees": list(worktrees.values())}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected command")

    auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)

    # 1. Keyed ensure_workspace is idempotent on --creation-key!
    wt1 = auth.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    wt1_retry = auth.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    assert wt1 == wt1_retry == "wt-1"

    # 2. Safe finalize refusal returns False (retaining cleanup record); once safe, returns True!
    refuse_finalize_ids.add("wt-1")
    assert auth.release_workspace("wt-1", task_id="t1") is False
    refuse_finalize_ids.discard("wt-1")
    assert auth.release_workspace("wt-1", task_id="t1") is True
    # Already-missing worktree also returns True cleanly.
    assert auth.release_workspace("wt-gone", task_id="t1") is True

    # 3. release_workspace_by_dedup_key locates active worktree by creation_key and finalizes!
    wt2 = auth.ensure_workspace(repo="org/repo", task_id="t2", dedup_key="dk-2")
    assert wt2 == "wt-2"
    assert auth.release_workspace_by_dedup_key("dk-2", task_id="t2") is True
    assert worktrees["wt-2"]["status"] == "finalized"

    # 4. Non-zero create failure surfaces WorkspaceAdapterError!
    failing_auth = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=lambda argv, _t: subprocess.CompletedProcess(list(argv), 1, "", "disk error"),
    )
    with pytest.raises(WorkspaceAdapterError, match="disk error"):
        failing_auth.ensure_workspace(repo="org/repo", task_id="t3", dedup_key="dk-3")


def test_runtime_wiring_env_and_full_supervisor_v2_loop(tmp_path: Path) -> None:
    assert core_v2_enabled_from_env({}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "0"}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "1"}) is True
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "true"}) is True

    tok = "loop-secret-token"
    state = _MiniBridgeState(tok)
    server, base_url = _start_mini_bridge(state)
    worktrees: dict[str, dict[str, Any]] = {}

    def _wt_runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if "create" in cmd:
            ck = cmd[cmd.index("--creation-key") + 1]
            wt_id = f"wt-loop-{len(worktrees) + 1}"
            worktrees[wt_id] = {"id": wt_id, "creation_key": ck, "status": "active"}
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"worktree": {"id": wt_id}}), ""
            )
        if "finalize" in cmd:
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            worktrees[wt_id]["status"] = "finalized"
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        return subprocess.CompletedProcess(
            cmd, 0, json.dumps({"worktrees": list(worktrees.values())}), ""
        )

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

        # Complete task -> next loop cycle ends bridge session and finalizes worktree cleanly!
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
        done = store.get_task(t.id)
        assert done is not None and done.status is TaskStatusV2.COMPLETED
    finally:
        store.close()
        server.shutdown()
        server.server_close()
