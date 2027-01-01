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
from agent_dispatch.core_v2.bridge_adapter import (
    WORKSPACE_CREATION_PROTOCOL_VERSION,
    workspace_creation_caller_id,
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
        self.protocol_version: int | None = WORKSPACE_CREATION_PROTOCOL_VERSION
        self.min_protocol_version: int = 1
        self.directory_creation_supported: bool = True
        self.directory_replay_supported: bool = False
        self.create_delay_s = 0.0
        self._seq = 0

    def create_atomic(self, body: dict[str, Any]) -> dict[str, Any]:
        creation_key = str(body.get("creation_key") or "")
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
            allocated_wt_id = body.get("worktree_id") or f"wt-bridge-alloc-{self._seq}"
            # Reproduce Bridge's actual workspace_creation.py caller_id and nested receipt!
            real_caller_id = workspace_creation_caller_id("my-project", creation_key)
            sess = {
                "session_id": sid,
                "name": sid,
                "status": "running" if prompt else "idle",
                "caller_id": real_caller_id,
                "agent_name": agent,
                "target_dir": body.get("target_dir"),
                "turn_count": 1 if prompt else 0,
                "creation": {
                    "version": 1,
                    "status": "complete",
                    "worktree": {"id": allocated_wt_id, "repo": "my-project"},
                },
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
            if self.path == "/health":
                payload: dict[str, Any] = {"status": "ok"}
                if state.protocol_version is not None:
                    payload["protocol_version"] = state.protocol_version
                    payload["min_protocol_version"] = state.min_protocol_version
                caps: dict[str, int] = {}
                if state.directory_creation_supported:
                    caps["directory_keyed_creation"] = 1
                if state.directory_replay_supported:
                    caps["directory_keyed_creation_replay"] = 1
                if caps:
                    payload["capabilities"] = caps
                self._send_json(200, payload)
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
            if self.path == "/api/v1/sessions/workspace-creations":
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

        # R2 #1: Old/unversioned Bridge daemon is refused BEFORE any POST /workspace-creations!
        state.protocol_version = 33
        old_client = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        with pytest.raises(BridgeAdapterError, match="protocol 34"):
            old_client.ensure_session(
                dedup_key="dispatch:old:attempt:1",
                target="worker-a",
                worktree_id=None,
                prompt="should refuse old peer",
                task_id="old",
            )
        state.protocol_version = None
        unver_client = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        with pytest.raises(BridgeAdapterError, match="protocol 34"):
            unver_client.ensure_session(
                dedup_key="dispatch:unver:attempt:1",
                target="worker-a",
                worktree_id=None,
                prompt="should refuse unversioned peer",
                task_id="unver",
            )
        assert not any(m == "POST" for m, _p in state.requests)
        state.protocol_version = WORKSPACE_CREATION_PROTOCOL_VERSION

        # R2 #2: Receiver-allocated workspace returned in nested creation.worktree.id is captured
        # even when no input worktree_id was supplied!
        ref_alloc = client.ensure_session(
            dedup_key="dispatch:alloc:attempt:1",
            target="worker-a",
            worktree_id=None,
            prompt="allocate worktree on bridge",
            task_id="alloc",
        )
        assert ref_alloc.session_id == "br-1"
        assert ref_alloc.worktree_id == "wt-bridge-alloc-1"
        client.stop_session("br-1", dedup_key="stop-alloc")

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
        assert ref1.session_id == ref2.session_id == "br-2"
        assert ref1.worktree_id == "wt-1"
        assert state.turns["br-2"] == ["implement feature"]
        # Simulate fast completion (status becomes idle) then a delayed retry: still 1 turn!
        state.sessions["br-2"]["status"] = "idle"
        ref3 = client.ensure_session(
            dedup_key="dispatch:t1:attempt:1",
            target="worker-a",
            worktree_id="wt-1",
            prompt="implement feature",
            task_id="t1",
        )
        assert ref3.session_id == "br-2"
        assert state.turns["br-2"] == ["implement feature"]
        assert state.seen_auth_headers and all("*" not in h for h in state.seen_auth_headers)

        # 2. get_session_status returns live status, None on 404, raises on 503 outage!
        st = client.get_session_status("br-2")
        assert st is not None and st.session_id == "br-2" and st.state == "idle"
        assert client.get_session_status("missing-sid") is None
        state.fail_get_status = 503
        with pytest.raises(BridgeAdapterError, match="503"):
            client.get_session_status("br-2")
        state.fail_get_status = None

        # R2 #3: Bridge stamps caller_id = acquisition:creation:<digest>; without owner-supported
        # lookup, stop_session_by_dedup_key MUST return False (retain obligation), and with lookup
        # it stops the matching session and returns True!
        client.ensure_session(
            dedup_key="dispatch:t2:attempt:1",
            target="worker-a",
            worktree_id="wt-2",
            prompt="second task",
            task_id="t2",
        )
        assert client.stop_session_by_dedup_key(
            "dispatch:t2:attempt:1", stop_dedup_key="stop-t2"
        ) is False
        assert "br-3" in state.sessions

        client_with_lookup = HttpKeyedBridgeClient(
            base_url=base_url,
            token=tok,
            timeout_s=5.0,
            session_key_lookup=lambda dk: state.by_creation_key.get(dk),
        )
        assert client_with_lookup.stop_session_by_dedup_key(
            "dispatch:t2:attempt:1", stop_dedup_key="stop-t2"
        ) is True
        assert "br-3" not in state.sessions

        # 4. stop_session is idempotent (succeeds on live and on already-absent 404)!
        client.stop_session("br-2", dedup_key="stop-t1")
        assert "br-2" not in state.sessions
        client.stop_session("br-2", dedup_key="stop-t1")

        # R2 #5 & R3 #1/#2: Discovery caching watches active.json (not active-endpoint.json),
        # invalidates on route replacement within TTL, and follows routing with settle grace on 404!
        disc_dir = tmp_path / "disc-cache"
        disc_dir.mkdir()
        auth_file = disc_dir / "auth.yaml"
        active_file = disc_dir / "active.json"
        auth_file.write_text(f"token: {tok}\n", encoding="utf-8")
        active_file.write_text(json.dumps({"base_url": base_url}), encoding="utf-8")

        state2 = _MiniBridgeState(tok)
        state2.sessions["live-on-new"] = {
            "session_id": "live-on-new",
            "status": "running",
            "caller_id": "c-new",
        }
        server2, base_url2 = _start_mini_bridge(state2)
        try:
            active_url_box = [base_url]
            disc_calls = 0

            def _fake_discover(_cfg_dir: Path) -> tuple[str, str]:
                nonlocal disc_calls
                disc_calls += 1
                return active_url_box[0], tok

            monkeypatch.setattr(
                "agent_dispatch.core_v2.bridge_adapter._discover_bridge_connection",
                _fake_discover,
            )
            now_box = [100.0]
            sleeps: list[float] = []

            flip_on_sleep = [False]

            def _settle_sleep(sec: float) -> None:
                sleeps.append(sec)
                if flip_on_sleep[0]:
                    # Simulate active.json flipping to successor Bridge #2 during settle grace!
                    active_url_box[0] = base_url2
                    active_file.write_text(json.dumps({"base_url": base_url2}), encoding="utf-8")

            cached_client = HttpKeyedBridgeClient(
                config_dir=disc_dir,
                discovery_ttl_s=30.0,
                cutover_settle_s=0.25,
                clock_fn=lambda: now_box[0],
                sleep_fn=_settle_sleep,
            )
            # R4 #1: 5 repeated 404s for the same absent session on an unchanged route settle ONCE
            # (1 sleep, 3 discoveries on first 404, 0 extra sleeps/discoveries on subsequent 404s)!
            for _ in range(5):
                assert cached_client.get_session_status("missing-sid") is None
            assert len(sleeps) == 1
            disc_after_settled = disc_calls
            assert cached_client.get_session_status("missing-sid") is None
            assert len(sleeps) == 1
            assert disc_calls == disc_after_settled

            # Reset to retiring Bridge #1 with cutover enabled -> first 404 settles and follows Bridge #2!
            flip_on_sleep[0] = True
            active_url_box[0] = base_url
            cached_client._invalidate_connection()
            disc_before_route_flip = disc_calls
            assert cached_client.get_session_status("live-on-new") is not None
            # Retiring Bridge #1 returned 404 -> settle grace flipped route to Bridge #2 -> found live!
            assert sleeps and sleeps[-1] == 0.25
            assert disc_calls > disc_before_route_flip

            # Verify active.json mtime change within TTL invalidates cache immediately!
            disc_before_mtime = disc_calls
            active_file.write_text(json.dumps({"base_url": base_url2, "gen": 2}), encoding="utf-8")
            import os as _os

            new_ns = active_file.stat().st_mtime_ns + 5_000_000_000
            _os.utime(active_file, ns=(new_ns, new_ns))
            st_new = cached_client.get_session_status("live-on-new")
            assert st_new is not None and st_new.state == "running"
            assert disc_calls == disc_before_mtime + 1
            # 5 subsequent polls within TTL reuse the cached connection (0 extra discoveries)!
            for _ in range(5):
                assert cached_client.get_session_status("live-on-new") is not None
            assert disc_calls == disc_before_mtime + 1

            # Verify DELETE 404 on retiring Bridge #1 follows cutover to Bridge #2 and stops live-on-new!
            active_url_box[0] = base_url
            cached_client._invalidate_connection()
            cached_client.stop_session("live-on-new", dedup_key="stop-cutover")
            assert "live-on-new" not in state2.sessions
        finally:
            server2.shutdown()
            server2.server_close()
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
            if "--capabilities" in cmd:
                return subprocess.CompletedProcess(
                    cmd, 2, "", "unrecognized arguments: --capabilities"
                )
            proj = cmd[cmd.index("-p") + 1]
            # R1 #4 & R2 #6: -p receives registered project name and --no-owner avoids CWD inheritance!
            assert "/" not in proj and proj == "my-project"
            assert "--no-owner" in cmd or "--owner-ref" in cmd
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
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"success": False, "error": "worktree_not_found"}),
                    f"worktree not found: {wt_id}",
                )
            if wt_id in refuse_finalize_ids:
                # R2 #4: Include misleading 'not found' / 'already finalized' filenames in refusal!
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"success": False, "error": "unmerged_commits"}),
                    "refused: dirty file 'not found.txt' and 'already finalized.md'",
                )
            worktrees[wt_id]["status"] = "finalized"
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected command")

    # Without keyed_lookup: release_workspace_by_dedup_key returns False (retains obligation)!
    auth_no_lookup = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)
    wt1 = auth_no_lookup.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    # R2 #6: Replay from a different working directory produces identical ownerless create command!
    wt1_retry = auth_no_lookup.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    assert wt1 == wt1_retry == "wt-1"
    create_cmds = [c for c in seen_argvs if "create" in c]
    assert len(create_cmds) == 2 and create_cmds[0] == create_cmds[1] and "--no-owner" in create_cmds[0]
    assert auth_no_lookup.release_workspace_by_dedup_key("dk-1", task_id="t1", repo="org/repo") is False
    assert worktrees["wt-1"]["status"] == "active"

    # R2 #4: Safe finalize refusal with misleading filenames ('not found.txt') MUST return False!
    refuse_finalize_ids.add("wt-1")
    assert auth_no_lookup.release_workspace("wt-1", task_id="t1", repo="org/repo") is False
    refuse_finalize_ids.discard("wt-1")
    assert auth_no_lookup.release_workspace("wt-1", task_id="t1", repo="org/repo") is True
    # Structured worktree_not_found error confirms absence -> True.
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

    # Host-prefixed slugs resolve cleanly across IPv6, single-label hosts, and nested namespaces
    # without truncating repository paths or collapsing distinct IPv6 authorities.
    def _multi_host_runner(argv: Sequence[str], _t: float) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            list(argv),
            0,
            json.dumps({
                "version": 1,
                "repos": [
                    {"name": "gh-repo", "remote": "https://github.com/org/repo.git"},
                    {"name": "gt-repo", "remote": "https://gitea.example.test/org/repo.git"},
                    {"name": "ipv6-one", "remote": "https://[2001:db8::1]/org/repo.git"},
                    {"name": "nested-b", "remote": "https://forge.example.test/team-b/common/repo.git"},
                    {"name": "single-host", "remote": "ssh://git@forge/org/repo.git"},
                    {"name": "scp-num", "remote": "git@forge:123/team/repo.git"},
                    {"name": "ipv6-scp-num", "remote": "git@[2001:db8::1]:123/team/repo.git"},
                    {"name": "ported-https", "remote": "https://forge.example.test:8443/org/repo.git"},
                    {"name": "ipv6-ported", "remote": "https://[2001:db8::1]:8443/org/repo.git"},
                ],
            }),
            "",
        )

    multi_auth = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"], runner=_multi_host_runner
    )
    assert multi_auth.resolve_project("gitea.example.test/org/repo") == "gt-repo"
    assert multi_auth.resolve_project("github.com/org/repo") == "gh-repo"
    assert multi_auth.resolve_project("https://[2001:db8::1]/org/repo") == "ipv6-one"
    assert multi_auth.resolve_project("https://forge.example.test:8443/org/repo") == "ported-https"
    assert multi_auth.resolve_project("https://[2001:db8::1]:8443/org/repo") == "ipv6-ported"
    assert multi_auth.resolve_project("forge/org/repo") == "single-host"
    assert multi_auth.resolve_project("forge.example.test/team-b/common/repo") == "nested-b"
    assert multi_auth.resolve_project("forge/123/team/repo") == "scp-num"
    assert multi_auth.resolve_project("[2001:db8::1]/123/team/repo") == "ipv6-scp-num"
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("org/repo")
    # Explicit mismatched ports (both hostname and bracketed IPv6) must be rejected.
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("https://forge.example.test:9443/org/repo")
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("https://[2001:db8::1]:9443/org/repo")
    # Shortened selectors dropping numeric SCP namespaces must be rejected.
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("forge/team/repo")
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("[2001:db8::1]/team/repo")
    # Distinct IPv6 host must never match [2001:db8::1].
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("https://[2001:db8::2]/org/repo")
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("[2001:db8::2]/org/repo")
    # Distinct nested namespace on the same host must never collide with team-b/common/repo.
    with pytest.raises(WorkspaceAdapterError, match="did not resolve uniquely"):
        multi_auth.resolve_project("forge.example.test/team-a/common/repo")


def test_emitter_run_tick_surfaces_nonzero_returncode_as_error() -> None:
    from types import SimpleNamespace
    from typing import cast

    from agent_dispatch.client import DispatchClient
    from agent_dispatch.producers import emitter

    class _LeaseClient:
        def acquire_schedule_lease(
            self, *_args: Any, **_kw: Any
        ) -> dict[str, Any]:
            return {"granted": True, "lease": {"holder": "host-a"}}

    def _runner(_command: Any, **_kwargs: Any) -> Any:
        return SimpleNamespace(returncode=1, stdout="", stderr="readiness gate closed\n")

    result = emitter.run_tick(
        cast(DispatchClient, _LeaseClient()),
        {
            "id": "review-emitter",
            "command": ["fake-emitter"],
            "interval_seconds": 30,
            "task_output": "json",
        },
        holder="host-a",
        runner=_runner,
    )
    assert result["held"] is True
    assert result["returncode"] == 1
    assert result["created"] == []
    assert isinstance(result["error"], str)
    assert "exited 1" in result["error"]
    assert "readiness gate closed" in result["error"]


def test_runtime_wiring_env_bounded_memory_and_full_supervisor_v2_loop(tmp_path: Path) -> None:
    assert core_v2_enabled_from_env({}) is True
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": ""}) is True
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "0"}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "false"}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "no"}) is False
    assert core_v2_enabled_from_env({"AGENT_DISPATCH_CORE_V2": "off"}) is False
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
        # R5 #1: Bare venue 'worker-a' is qualified with the task's resolved Worktrees project!
        assert state.sessions[att.bridge_session_id]["agent_name"] == "my-project@worker-a"
        assert att.worktree_id is not None and worktrees[att.worktree_id]["status"] == "active"

        # Already-qualified target preserves its explicit project without double-@!
        direct_client = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        ref_q = direct_client.ensure_session(
            dedup_key="dispatch:qual:attempt:1",
            target="explicit-proj@worker-a",
            worktree_id="wt-q",
            prompt="already qualified",
            task_id="t-qual",
            project="my-project",
        )
        assert state.sessions[ref_q.session_id]["agent_name"] == "explicit-proj@worker-a"
        direct_client.stop_session(ref_q.session_id, dedup_key="stop-qual")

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


def test_supervisor_v2_forwards_target_dir_and_omits_local_agent_alias(tmp_path: Path) -> None:
    tok = "dir-secret"
    state = _MiniBridgeState(tok)
    server, base_url = _start_mini_bridge(state)
    store, sup = create_supervisor_v2(
        db_path=tmp_path / "dispatch_dir.db",
        supervisor_id="sup-dir",
        bridge_base_url=base_url,
        bridge_token=tok,
        with_workspaces=False,
    )
    try:
        t = store.create_task(
            repo="org/repo",
            prompt="run local dir",
            target="local",
            payload={"target_dir": str(tmp_path)},
            now=100.0,
        ).task
        rep = sup.run_cycle(now=100.0)
        assert rep.dispatched == [t.id]
        att = store.active_attachment(t.id)
        assert att is not None
        sess = state.sessions[att.bridge_session_id]
        assert sess["target_dir"] == str(tmp_path)
        assert sess["agent_name"] is None

        # Worktree launches must NOT forward target_dir even if payload specifies one.
        direct = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        ref_wt = direct.ensure_session(
            dedup_key="dispatch:wt-no-dir:1",
            target="worker-a",
            worktree_id="wt-123",
            prompt="worktree authoritative",
            task_id="t-wt",
            project="my-project",
            target_dir=str(tmp_path),
        )
        assert state.sessions[ref_wt.session_id]["target_dir"] is None

        # Unsupported Bridge lacking directory_keyed_creation refuses new launches before POST,
        # while replay_only=True succeeds during rollback when directory_keyed_creation_replay is advertised.
        state.directory_creation_supported = False
        direct_old = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        with pytest.raises(BridgeAdapterError, match="directory_keyed_creation"):
            direct_old.ensure_session(
                dedup_key="dispatch:no-cap:1",
                target="local",
                worktree_id=None,
                prompt="should fail before post",
                task_id="t-nocap",
                target_dir=str(tmp_path),
            )
        state.directory_replay_supported = True
        direct_rb = HttpKeyedBridgeClient(base_url=base_url, token=tok, timeout_s=5.0)
        ref_rb = direct_rb.ensure_session(
            dedup_key="dispatch:rb-replay:1",
            target="local",
            worktree_id=None,
            prompt="rollback replay ok",
            task_id="t-rb",
            target_dir=str(tmp_path),
            replay_only=True,
        )
        assert ref_rb.session_id in state.sessions
    finally:
        store.close()
        server.shutdown()
        server.server_close()


def test_worktree_default_runner_terminates_descendant_tree_on_timeout(tmp_path: Path) -> None:
    """R6 #1: Timed-out Worktrees commands kill the full descendant tree via run_background_capture."""
    import os
    import sys
    import time

    from agent_dispatch.core_v2.worktree_adapter import _default_runner

    pid_file = tmp_path / "grandchild.pid"
    helper = tmp_path / "spawn_child.py"
    helper.write_text(
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        f"pathlib.Path({str(pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    with pytest.raises(WorkspaceAdapterError, match="timed out"):
        _default_runner([sys.executable, str(helper)], timeout_s=0.4)

    assert pid_file.exists()
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
    if sys.platform != "win32":
        deadline = time.monotonic() + 3.0
        alive = True
        while time.monotonic() < deadline:
            try:
                os.kill(grandchild_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.05)
        assert not alive, f"grandchild PID {grandchild_pid} survived runner timeout!"


def test_worktrees_workspace_authority_creation_timeout_and_pending_vs_terminal_reconciliation(
    tmp_path: Path,
) -> None:
    """ensure_workspace uses the extended create timeout, reconciles rc=3 pending creations via
    --reconcile-pending, distinguishes pending from terminal, and supervisor handles both cleanly."""
    from agent_dispatch.core_v2 import (
        SupervisorV2,
        TaskStoreV2,
        WorkspaceCreationPendingError,
        WorkspaceCreationTerminalError,
    )
    from agent_dispatch.core_v2.worktree_adapter import (
        _CREATE_TIMEOUT_S,
        _DEFAULT_TIMEOUT_S,
        _RECONCILE_TIMEOUT_S,
    )

    seen_calls: list[tuple[list[str], float]] = []
    mode = {"behavior": "reconcile_complete"}

    def _runner(argv: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        seen_calls.append((cmd, timeout_s))
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}),
                "",
            )
        if "create" in cmd and "--capabilities" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "schema": "agent-worktrees.create-capabilities.v1",
                    "version": 1,
                    "reconcile_pending": True,
                }),
                "",
            )
        if "create" in cmd and "--reconcile-pending" not in cmd:
            if mode["behavior"] == "direct_terminal":
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({
                        "error": "The original allocation is permanently terminal",
                        "creation": {
                            "version": 1, "status": "terminal", "repeat_new": False,
                            "lifecycle_verified": True,
                        },
                        "worktree": {"id": "wt-dead-1"},
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                cmd,
                3,
                json.dumps({
                    "error": "Creation is pending or interrupted; reconcile the original allocation, never create again",
                    "creation": {"version": 1, "status": "pending", "repeat_new": False},
                    "worktree": {"id": "wt-orig-1", "path": str(tmp_path / "wt-orig-1")},
                }),
                "",
            )
        if "create" in cmd and "--reconcile-pending" in cmd:
            if mode["behavior"] == "reconcile_complete":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "worktree": {"id": "wt-orig-1", "path": str(tmp_path / "wt-orig-1")},
                        "creation": {"version": 1, "status": "complete", "replayed": True, "reconciled": True},
                    }),
                    "",
                )
            if mode["behavior"] == "reconcile_terminal":
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({
                        "error": "The original allocation was removed or retired",
                        "creation": {
                            "version": 1, "status": "terminal", "repeat_new": False,
                            "lifecycle_verified": True,
                        },
                        "worktree": {"id": "wt-orig-1"},
                    }),
                    "",
                )
            if mode["behavior"] == "reconcile_still_pending":
                return subprocess.CompletedProcess(
                    cmd,
                    3,
                    json.dumps({
                        "error": "Original creation is still active; wait before reconciling",
                        "creation": {"version": 1, "status": "pending", "repeat_new": False},
                        "worktree": {"id": "wt-orig-1"},
                    }),
                    "",
                )
        if "finalize" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)

    # 1. Create uses _CREATE_TIMEOUT_S (180s > 60s), while repos list / reconcile use _DEFAULT_TIMEOUT_S (60s),
    #    and rc=3 pending reconciles cleanly to the original wt-orig-1 identity!
    wt_id = auth.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-orig")
    assert wt_id == "wt-orig-1"
    assert auth.resolve_workspace_path("wt-orig-1", repo="org/repo") == str(tmp_path / "wt-orig-1")
    create_timeouts = [
        t for cmd, t in seen_calls
        if "create" in cmd and "--reconcile-pending" not in cmd and "--capabilities" not in cmd
    ]
    reconcile_timeouts = [t for cmd, t in seen_calls if "--reconcile-pending" in cmd]
    assert create_timeouts == [_CREATE_TIMEOUT_S] and _RECONCILE_TIMEOUT_S < _DEFAULT_TIMEOUT_S < _CREATE_TIMEOUT_S
    assert reconcile_timeouts == [_RECONCILE_TIMEOUT_S]

    # 2. Still-pending raises WorkspaceCreationPendingError preserving worktree_id.
    mode["behavior"] = "reconcile_still_pending"
    with pytest.raises(WorkspaceCreationPendingError) as pend_err:
        auth.ensure_workspace(repo="org/repo", task_id="t2", dedup_key="dk-pend")
    assert pend_err.value.worktree_id == "wt-orig-1"
    assert pend_err.value.creation_status == "pending"

    # 3. Terminal (both direct and reconciled) raises WorkspaceCreationTerminalError preserving worktree_id.
    mode["behavior"] = "reconcile_terminal"
    with pytest.raises(WorkspaceCreationTerminalError) as term_err:
        auth.ensure_workspace(repo="org/repo", task_id="t3", dedup_key="dk-term-rec")
    assert term_err.value.worktree_id == "wt-orig-1"
    assert term_err.value.creation_status == "terminal"

    mode["behavior"] = "direct_terminal"
    with pytest.raises(WorkspaceCreationTerminalError) as direct_term_err:
        auth.ensure_workspace(repo="org/repo", task_id="t4", dedup_key="dk-term-dir")
    assert direct_term_err.value.worktree_id == "wt-dead-1"

    # 4. release_workspace_by_dedup_key resolves reconciled worktree, finalizes it, and returns True on terminal.
    mode["behavior"] = "reconcile_complete"
    assert auth.release_workspace_by_dedup_key("dk-orig", task_id="t1", repo="org/repo") is True
    mode["behavior"] = "reconcile_terminal"
    assert auth.release_workspace_by_dedup_key("dk-term-rec", task_id="t3", repo="org/repo") is True
    mode["behavior"] = "reconcile_still_pending"
    assert auth.release_workspace_by_dedup_key("dk-pend", task_id="t2", repo="org/repo") is False

    # 5. SupervisorV2 distinguishes pending (preserves dedup_key without prematurely setting pending_worktree_id)
    #    from terminal (immediately reclaims without enqueuing futile workspace-key cleanup).
    store = TaskStoreV2(tmp_path / "sup_ws.db")
    tok = "sup-tok"
    bstate = _MiniBridgeState(tok)
    bserver, burl = _start_mini_bridge(bstate)
    try:
        sup = SupervisorV2(
            store=store,
            bridge=HttpKeyedBridgeClient(base_url=burl, token=tok, timeout_s=5.0),
            workspaces=auth,
            supervisor_id="sup-ws",
            repo="org/repo",
            target="worker-a",
            max_concurrent=1,
            max_attempts=3,
        )
        t_pend = store.create_task(repo="org/repo", prompt="pending test", now=100.0).task
        mode["behavior"] = "reconcile_still_pending"
        rep1 = sup.run_cycle(now=100.0)
        assert rep1.dispatched == []
        row_p = store.get_task(t_pend.id)
        assert row_p is not None and row_p.status is TaskStatusV2.QUEUED
        assert row_p.pending_dedup_key is not None
        assert row_p.pending_worktree_id is None

        # Next cycle after original allocation finishes reconciling -> dispatches using wt-orig-1!
        mode["behavior"] = "reconcile_complete"
        rep2 = sup.run_cycle(now=200.0)
        assert rep2.dispatched == [t_pend.id]
        att = store.active_attachment(t_pend.id)
        assert att is not None and att.worktree_id == "wt-orig-1"
        store.complete_task(t_pend.id, worker="sup-ws", now=210.0)
        sup.run_cycle(now=215.0)

        # Terminal creation -> immediately reclaimed with no workspace-key cleanup queued!
        t_term = store.create_task(repo="org/repo", prompt="terminal test", now=300.0).task
        mode["behavior"] = "direct_terminal"
        rep3 = sup.run_cycle(now=300.0)
        assert rep3.timed_out_rounds == [t_term.id]
        assert store.list_workspace_key_cleanups(repo="org/repo") == []
    finally:
        store.close()
        bserver.shutdown()
        bserver.server_close()


def test_worktrees_workspace_authority_mixed_version_capabilities_and_distinct_failure_outcomes() -> None:
    """Older provider without --capabilities never receives --reconcile-pending and retains cleanup obligations;
    owner conflict / rc=2 failures are never relabeled as pending."""
    from agent_dispatch.core_v2 import (
        WorkspaceCreationPendingError,
        WorkspaceCreationTerminalError,
    )

    # 1. Mixed-version old provider: rejects --capabilities with rc=2 -> never sends --reconcile-pending!
    old_seen: list[list[str]] = []

    def _old_provider_runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        old_seen.append(cmd)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}), "",
            )
        if "--capabilities" in cmd:
            return subprocess.CompletedProcess(cmd, 2, "", "unrecognized arguments: --capabilities")
        if "--reconcile-pending" in cmd:
            raise AssertionError("must not send --reconcile-pending to an older runtime")
        return subprocess.CompletedProcess(
            cmd,
            3,
            json.dumps({
                "error": "Creation is pending",
                "creation": {"version": 1, "status": "pending", "repeat_new": False},
                "worktree": {"id": "wt-old-1"},
            }),
            "",
        )

    old_auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_old_provider_runner)
    with pytest.raises(WorkspaceCreationPendingError, match="does not advertise --reconcile-pending") as old_exc:
        old_auth.ensure_workspace(repo="org/repo", task_id="t-old", dedup_key="dk-old")
    assert old_exc.value.worktree_id == "wt-old-1"
    # Keyed cleanup retains uncertain obligation (False) without invoking --reconcile-pending or re-probing!
    assert old_auth.release_workspace_by_dedup_key("dk-old", task_id="t-old", repo="org/repo") is False
    assert sum(1 for c in old_seen if "--capabilities" in c) == 1
    assert not any("--reconcile-pending" in c for c in old_seen)

    # 2. New provider returning conflict or rc=2 on --reconcile-pending -> distinct WorkspaceAdapterError
    #    (NOT WorkspaceCreationPendingError!), and keyed cleanup retains obligation (False)!
    rec_mode: dict[str, Any] = {"status": "conflict", "rc": 1}

    def _new_provider_error_runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}), "",
            )
        if "--capabilities" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({
                    "schema": "agent-worktrees.create-capabilities.v1",
                    "version": 1,
                    "reconcile_pending": True,
                }), "",
            )
        if "--reconcile-pending" in cmd:
            if rec_mode["rc"] == 2:
                return subprocess.CompletedProcess(cmd, 2, "", "unrecognized arguments: --reconcile-pending")
            return subprocess.CompletedProcess(
                cmd,
                int(rec_mode["rc"]),
                json.dumps({
                    "error": "The original allocation was replaced",
                    "creation": {
                        "version": 1,
                        "status": rec_mode["status"],
                        "repeat_new": False,
                        **({"lifecycle_verified": rec_mode["lifecycle_verified"]}
                           if "lifecycle_verified" in rec_mode else {}),
                    },
                }),
                "",
            )
        return subprocess.CompletedProcess(
            cmd,
            3,
            json.dumps({
                "error": "Creation is pending",
                "creation": {"version": 1, "status": "pending", "repeat_new": False},
                "worktree": {"id": "wt-conf-1"},
            }),
            "",
        )

    new_auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_new_provider_error_runner)
    with pytest.raises(WorkspaceAdapterError, match="status=conflict") as conf_exc:
        new_auth.ensure_workspace(repo="org/repo", task_id="t-conf", dedup_key="dk-conf")
    assert not isinstance(conf_exc.value, WorkspaceCreationPendingError)
    assert new_auth.release_workspace_by_dedup_key("dk-conf", task_id="t-conf", repo="org/repo") is False

    rec_mode["rc"] = 2
    with pytest.raises(WorkspaceAdapterError, match="rc=2") as rc2_exc:
        new_auth.ensure_workspace(repo="org/repo", task_id="t-rc2", dedup_key="dk-rc2")
    assert not isinstance(rc2_exc.value, WorkspaceCreationPendingError)
    assert new_auth.release_workspace_by_dedup_key("dk-rc2", task_id="t-rc2", repo="org/repo") is False

    # 3. release_workspace_by_dedup_key retains uncertain cleanup obligations on not_found, refused,
    #    and unverified terminal (lifecycle_verified=False / omitted); ONLY verified terminal clears!
    for uncertain_status in ("not_found", "refused"):
        rec_mode["rc"] = 1
        rec_mode["status"] = uncertain_status
        rec_mode.pop("lifecycle_verified", None)
        assert new_auth.release_workspace_by_dedup_key(
            f"dk-{uncertain_status}", task_id=f"t-{uncertain_status}", repo="org/repo"
        ) is False
    rec_mode["rc"] = 1
    rec_mode["status"] = "terminal"
    rec_mode["lifecycle_verified"] = False
    assert new_auth.release_workspace_by_dedup_key("dk-unver-term", task_id="t-unver", repo="org/repo") is False
    with pytest.raises(WorkspaceAdapterError) as unver_exc:
        new_auth.ensure_workspace(repo="org/repo", task_id="t-unver", dedup_key="dk-unver-term")
    assert not isinstance(unver_exc.value, WorkspaceCreationTerminalError)

    rec_mode["lifecycle_verified"] = True
    assert new_auth.release_workspace_by_dedup_key("dk-term-only", task_id="t-term", repo="org/repo") is True
    with pytest.raises(WorkspaceCreationTerminalError):
        new_auth.ensure_workspace(repo="org/repo", task_id="t-term", dedup_key="dk-term-only")


def test_worktrees_workspace_authority_capability_cache_refreshes_on_upgrade_and_rollback(
    tmp_path: Path,
) -> None:
    """Within the same WorktreesWorkspaceAuthority instance, cached --reconcile-pending capability
    invalidates on runtime binary replacement, TTL expiry, and rc=2 rollback."""
    from agent_dispatch.core_v2 import WorkspaceCreationPendingError

    bin_path = tmp_path / "fake-agent-worktrees.bin"
    bin_path.write_text("v1", encoding="utf-8")
    now_box = {"t": 100.0}
    runtime_state = {"supports_reconcile": False}
    seen_cap_probes = 0

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        nonlocal seen_cap_probes
        cmd = list(argv)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}), "",
            )
        if "--capabilities" in cmd:
            seen_cap_probes += 1
            if runtime_state["supports_reconcile"]:
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({
                        "schema": "agent-worktrees.create-capabilities.v1",
                        "version": 1,
                        "reconcile_pending": True,
                    }), "",
                )
            return subprocess.CompletedProcess(cmd, 2, "", "unrecognized arguments: --capabilities")
        if "--reconcile-pending" in cmd:
            if not runtime_state["supports_reconcile"]:
                return subprocess.CompletedProcess(cmd, 2, "", "unrecognized arguments: --reconcile-pending")
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "worktree": {"id": "wt-upgraded-1"},
                    "creation": {"version": 1, "status": "complete", "replayed": True, "reconciled": True},
                }),
                "",
            )
        return subprocess.CompletedProcess(
            cmd,
            3,
            json.dumps({
                "error": "Creation is pending",
                "creation": {"version": 1, "status": "pending", "repeat_new": False},
                "worktree": {"id": "wt-upgraded-1"},
            }),
            "",
        )

    auth = WorktreesWorkspaceAuthority(
        launch_prefix=[str(bin_path)],
        runner=_runner,
        capability_cache_ttl_s=60.0,
        clock=lambda: now_box["t"],
    )

    # 1. Older runtime: caches False within TTL (only 1 probe across 2 calls).
    with pytest.raises(WorkspaceCreationPendingError, match="does not advertise --reconcile-pending"):
        auth.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1")
    assert auth.release_workspace_by_dedup_key("dk-1", task_id="t1", repo="org/repo") is False
    assert seen_cap_probes == 1

    # 2. In-place upgrade of the selected runtime binary (different size/mtime) -> immediately invalidates False!
    runtime_state["supports_reconcile"] = True
    bin_path.write_text("v2-upgraded-binary", encoding="utf-8")
    assert auth.ensure_workspace(repo="org/repo", task_id="t1", dedup_key="dk-1") == "wt-upgraded-1"
    assert seen_cap_probes == 2

    # 3. Rollback while TTL has NOT expired yet (binary file unchanged, simulated rollback returning rc=2):
    #    rc=2 immediately invalidates the cached True so the next cycle re-probes and stays False!
    runtime_state["supports_reconcile"] = False
    with pytest.raises(WorkspaceAdapterError, match="rc=2"):
        auth.ensure_workspace(repo="org/repo", task_id="t2", dedup_key="dk-2")
    with pytest.raises(WorkspaceCreationPendingError, match="does not advertise --reconcile-pending"):
        auth.ensure_workspace(repo="org/repo", task_id="t2", dedup_key="dk-2")
    assert seen_cap_probes == 3

    # 4. Upgrade again without changing binary bytes -> TTL expiry (60s) forces a fresh capability probe!
    runtime_state["supports_reconcile"] = True
    now_box["t"] += 61.0
    assert auth.ensure_workspace(repo="org/repo", task_id="t3", dedup_key="dk-3") == "wt-upgraded-1"
    assert seen_cap_probes == 4

    # 5. Runtime-level failure cooldown: rc=1, malformed JSON, and timeout/exception failures cache
    #    False for capability_failure_cooldown_s across distinct tasks/keys and invalidate on binary change!
    fail_mode: dict[str, str] = {"kind": "rc1"}
    fail_probes = 0

    def _failing_cap_runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        nonlocal fail_probes
        cmd = list(argv)
        if "repos" in cmd and "list" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}), "",
            )
        if "--capabilities" in cmd:
            fail_probes += 1
            if fail_mode["kind"] == "rc1":
                return subprocess.CompletedProcess(cmd, 1, "", "transient runtime error")
            if fail_mode["kind"] == "malformed":
                return subprocess.CompletedProcess(cmd, 0, "not-json{", "")
            if fail_mode["kind"] == "exc":
                raise WorkspaceAdapterError("capability probe timed out")
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({
                    "schema": "agent-worktrees.create-capabilities.v1",
                    "version": 1,
                    "reconcile_pending": True,
                }), "",
            )
        if "--reconcile-pending" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({
                    "worktree": {"id": "wt-recovered-1"},
                    "creation": {"version": 1, "status": "complete", "replayed": True, "reconciled": True},
                }), "",
            )
        return subprocess.CompletedProcess(
            cmd, 3, json.dumps({
                "error": "pending",
                "creation": {"version": 1, "status": "pending", "repeat_new": False},
                "worktree": {"id": "wt-recovered-1"},
            }), "",
        )

    fail_bin = tmp_path / "fail-aw.bin"
    fail_bin.write_text("v1", encoding="utf-8")
    fclock = {"t": 500.0}
    fauth = WorktreesWorkspaceAuthority(
        launch_prefix=[str(fail_bin)],
        runner=_failing_cap_runner,
        capability_cache_ttl_s=60.0,
        capability_failure_cooldown_s=15.0,
        clock=lambda: fclock["t"],
    )
    for kind in ("rc1", "malformed", "exc"):
        fail_mode["kind"] = kind
        before = fail_probes
        # First distinct task triggers 1 probe; second task & keyed cleanup within cooldown trigger 0 probes!
        with pytest.raises(WorkspaceCreationPendingError):
            fauth.ensure_workspace(repo="org/repo", task_id=f"ta-{kind}", dedup_key=f"dka-{kind}")
        with pytest.raises(WorkspaceCreationPendingError):
            fauth.ensure_workspace(repo="org/repo", task_id=f"tb-{kind}", dedup_key=f"dkb-{kind}")
        assert fauth.release_workspace_by_dedup_key(f"dkc-{kind}", task_id=f"tc-{kind}", repo="org/repo") is False
        assert fail_probes == before + 1
        fclock["t"] += 16.0  # advance past 15s cooldown for next failure class

    # Runtime binary replacement invalidates active cooldown immediately!
    fail_mode["kind"] = "exc"
    before_up = fail_probes
    with pytest.raises(WorkspaceCreationPendingError):
        fauth.ensure_workspace(repo="org/repo", task_id="t-pre-up", dedup_key="dk-pre-up")
    assert fail_probes == before_up + 1
    fail_mode["kind"] = "ok"
    fail_bin.write_text("v2-fixed-runtime", encoding="utf-8")
    assert fauth.ensure_workspace(repo="org/repo", task_id="t-post-up", dedup_key="dk-post-up") == "wt-recovered-1"
    assert fail_probes == before_up + 2


def test_supervisor_v2_keyed_workspace_cleanup_backs_off_and_bounds_per_cycle_work(
    tmp_path: Path,
) -> None:
    """Permanently pending keyed workspace cleanups back off per key and are bounded per cycle
    so they cannot repeatedly stall attachment reconciliation or task dispatch."""
    from agent_dispatch.core_v2 import SupervisorV2, TaskStoreV2

    calls: list[tuple[float, str]] = []
    clock = {"now": 100.0}

    class _PendingKeyWorkspaces:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id, dedup_key)
            return "wt-fresh-1"

        def release_workspace(self, worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            _ = (worktree_id, task_id, repo)
            return True

        def release_workspace_by_dedup_key(
            self, dedup_key: str, *, task_id: str, repo: str | None = None,
        ) -> bool:
            _ = (task_id, repo)
            calls.append((clock["now"], dedup_key))
            return False

    store = TaskStoreV2(tmp_path / "backoff.db")
    tok = "bo-tok"
    bstate = _MiniBridgeState(tok)
    bserver, burl = _start_mini_bridge(bstate)
    try:
        # Enqueue 4 permanently pending keyed workspace cleanups through the real store lifecycle.
        stuck_keys: list[str] = []
        for idx in range(4):
            t_s = store.create_task(
                repo="org/repo", prompt=f"stuck-{idx}", target="worker-a", now=90.0 + idx,
            ).task
            claimed = store.claim_next("sup-bo", repo="org/repo", target="worker-a", now=91.0 + idx)
            assert claimed is not None and claimed.id == t_s.id
            store.yield_claimed_attempt(
                t_s.id,
                "sup-bo",
                expected_attempt=claimed.attempt,
                retry_after=0.0,
                preserve_pending=True,
                launch_attempted=False,
                note="ws_timeout",
                now=92.0 + idx,
            )
            after_y = store.get_task(t_s.id)
            assert after_y is not None and after_y.pending_dedup_key is not None
            stuck_keys.append(after_y.pending_dedup_key)
            store.abandon_task(t_s.id, now=93.0 + idx)
        stuck_keys.sort()
        sup = SupervisorV2(
            store=store,
            bridge=HttpKeyedBridgeClient(base_url=burl, token=tok, timeout_s=5.0),
            workspaces=_PendingKeyWorkspaces(),
            supervisor_id="sup-bo",
            repo="org/repo",
            target="worker-a",
            max_concurrent=1,
            workspace_key_cleanup_retry_base_seconds=15.0,
            max_workspace_key_cleanups_per_cycle=2,
            monotonic_clock=lambda: clock["now"],
        )
        # Cycle 1 at t=100: bounded to 2 keys, leaving the other 2 for next cycle!
        clock["now"] = 100.0
        sup.run_cycle(now=100.0)
        assert [dk for _t, dk in calls] == stuck_keys[:2]

        # Cycle 2 at t=102: first 2 are in 15s backoff, so round-robin tries the other 2!
        clock["now"] = 102.0
        sup.run_cycle(now=102.0)
        assert [dk for _t, dk in calls] == stuck_keys

        # Cycle 3 at t=105: ALL 4 keys are in backoff -> ZERO cleanup calls, and a fresh task still dispatches!
        t_ok = store.create_task(repo="org/repo", prompt="healthy work", target="worker-a", now=105.0).task
        clock["now"] = 105.0
        rep3 = sup.run_cycle(now=105.0)
        assert len(calls) == 4
        assert rep3.dispatched == [t_ok.id]

        # Cycle 4 at t=115: first 2 exit 15s backoff and are retried once (next backoff = 30s).
        clock["now"] = 115.0
        sup.run_cycle(now=115.0)
        assert [dk for t, dk in calls if t == 115.0] == stuck_keys[:2]
        # Cycle 5 at t=135: first 2 are still in 30s backoff (due at 145), only last 2 (due at 117) run.
        clock["now"] = 135.0
        sup.run_cycle(now=135.0)
        assert [dk for t, dk in calls if t == 135.0] == stuck_keys[2:]
        # Cycle 6 at t=140: all 4 in backoff -> zero calls!
        clock["now"] = 140.0
        sup.run_cycle(now=140.0)
        assert [dk for t, dk in calls if t == 140.0] == []

        # Slow provider regression: aggregate budget (20s) stops after 1st slow key (22s elapsed)
        # before 2nd key, and retry cooldown starts from completion time (done_ts=222 + 15 = 237)!
        mono = {"t": 1000.0}
        slow_calls: list[tuple[float, str, float | None]] = []

        class _SlowKeyWorkspaces(_PendingKeyWorkspaces):
            def release_workspace_by_dedup_key(
                self,
                dedup_key: str,
                *,
                task_id: str,
                repo: str | None = None,
                timeout_budget_s: float | None = None,
            ) -> bool:
                _ = (task_id, repo)
                slow_calls.append((mono["t"], dedup_key, timeout_budget_s))
                mono["t"] += 22.0  # slow provider consumes >20s aggregate budget
                return False

        sup_slow = SupervisorV2(
            store=store,
            bridge=HttpKeyedBridgeClient(base_url=burl, token=tok, timeout_s=5.0),
            workspaces=_SlowKeyWorkspaces(),
            supervisor_id="sup-slow",
            repo="org/repo",
            target="worker-a",
            max_concurrent=1,
            workspace_key_cleanup_retry_base_seconds=15.0,
            max_workspace_key_cleanups_per_cycle=2,
            workspace_key_cleanup_budget_seconds=20.0,
            monotonic_clock=lambda: mono["t"],
        )
        # Cycle at t=200: only ONE slow key runs (2nd skipped because 20s budget exhausted!).
        sup_slow.run_cycle(now=200.0)
        assert len(slow_calls) == 1
        assert slow_calls[0][1] == stuck_keys[0]
        assert slow_calls[0][2] == 20.0
        # Next retry for stuck_keys[0] MUST be scheduled from completion (200+22+15=237), NOT 215!
        assert sup_slow._ws_key_cleanup_next_retry[stuck_keys[0]] == 237.0

        # Cold-cache owner/repo project lookup honors timeout_budget_s and aborts remaining probes if spent!
        cold_mono = {"t": 2000.0}
        cold_calls: list[tuple[list[str], float]] = []

        def _cold_runner(argv: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
            cmd = list(argv)
            cold_calls.append((cmd, timeout_s))
            if "repos" in cmd and "list" in cmd:
                cold_mono["t"] += 21.0  # cold lookup spends entire 20s budget
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"repos": [{"name": "my-proj", "remote": "https://github.com/org/repo.git"}]}), "",
                )
            raise AssertionError("must not invoke capabilities or reconcile after budget exhausted")

        cold_auth = WorktreesWorkspaceAuthority(
            launch_prefix=["agent-worktrees"],
            runner=_cold_runner,
            timeout_s=60.0,
            clock=lambda: cold_mono["t"],
        )
        assert cold_auth.release_workspace_by_dedup_key(
            "dk-cold", task_id="t-cold", repo="org/repo", timeout_budget_s=20.0
        ) is False
        assert len(cold_calls) == 1
        assert cold_calls[0][1] == 20.0
    finally:
        store.close()
        bserver.shutdown()
        bserver.server_close()


def test_worktrees_workspace_authority_dispatch_provenance_paired_finalize_and_dehydrate() -> None:
    """WorktreesWorkspaceAuthority stamps delegate/pool/task flags, finalizes paired -k first, and dehydrates."""
    from agent_dispatch.core_v2.worktree_adapter import _extract_last_json_object

    # Nested JSON followed by trailing human summary preserves the outer envelope.
    nested_text = '{"worktree":{"id":"wt-paired"},"creation":{"status":"complete"}}\nDone.\n'
    parsed_nested = _extract_last_json_object(nested_text)
    assert parsed_nested == {"worktree": {"id": "wt-paired"}, "creation": {"status": "complete"}}

    seen: list[list[str]] = []
    finalized: list[tuple[str, str]] = []
    paired_cleaned: list[tuple[str, str]] = []
    rehydrated: list[tuple[str, str]] = []
    dehydrated_cmds: list[list[str]] = []
    legacy_reconciled: list[list[str]] = []
    fail_paired_dehydrate = [False]
    fail_paired_cleanup = [False]
    supports_auto_paired_dehydrate = [True]
    supports_paired_rehydrate = [True]
    dehydrated_state: set[tuple[str, str]] = {("my-project", "wt-dehyd"), ("knowledge-repo", "wt-dehyd-k")}

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        seen.append(cmd)
        if "record" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if wt_id == "wt-legacy":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {"id": wt_id, "machine": "host-a", "local_pair": None},
                    }),
                    "",
                )
            if wt_id == "wt-renamed":
                # Supported machine rename: historical pair_ref has old-host, but provider
                # `local_pair.verified == True` proves local reciprocal pair!
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "machine": "new-host",
                            "pair_id": wt_id,
                            "pair_kind": "worktree",
                            "pair_role": "harness",
                            "pair_ref": "old-host/knowledge-repo/wt-renamed-k",
                            "local_pair": {
                                "verified": True,
                                "project": "knowledge-repo",
                                "worktree_id": "wt-renamed-k",
                                "pair_id": wt_id,
                            },
                        },
                    }),
                    "",
                )
            if wt_id == "wt-remote-pair":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "machine": "host-a",
                            "pair_id": wt_id,
                            "pair_kind": "worktree",
                            "pair_role": "harness",
                            "pair_ref": "other-host/knowledge-repo/wt-remote-pair-k",
                            "local_pair": {"verified": False},
                        },
                    }),
                    "",
                )
            if proj == "knowledge-repo":
                harness_id = wt_id[:-2] if wt_id.endswith("-k") else wt_id
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "machine": "host-a",
                            "pair_id": harness_id,
                            "pair_kind": "worktree",
                            "pair_role": "knowledge",
                            "pair_ref": f"host-a/my-project/{harness_id}",
                            "local_pair": None,
                        },
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "ok": True,
                    "worktree": {
                        "id": wt_id,
                        "machine": "host-a",
                        "pair_id": wt_id,
                        "pair_kind": "worktree",
                        "pair_role": "harness",
                        "pair_ref": f"host-a/knowledge-repo/{wt_id}-k",
                        "local_pair": {
                            "verified": True,
                            "project": "knowledge-repo",
                            "worktree_id": f"{wt_id}-k",
                            "pair_id": wt_id,
                        },
                    },
                }),
                "",
            )
        if "cleanup" in cmd and "--paired" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if fail_paired_cleanup[0]:
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"ok": False, "removed": False, "reason": "busy"}), "",
                )
            paired_cleaned.append((proj, wt_id))
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"ok": True, "removed": True, "worktree_id": wt_id}), "",
            )
        if "create" in cmd:
            if "--capabilities" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "schema": "agent-worktrees.create-capabilities.v1",
                        "reconcile_pending": True,
                    }),
                    "",
                )
            ck = cmd[cmd.index("--creation-key") + 1]
            if ck == "dispatch:t-legacy-alloc:attempt:1":
                if "--origin" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 1, json.dumps({"creation": {"status": "conflict"}}), "facts mismatch",
                    )
                assert "--reconcile-pending" in cmd
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "worktree": {"id": "wt-legacy-alloc"},
                        "creation": {"version": 1, "status": "complete", "replayed": True},
                    }),
                    "",
                )
            if "--reconcile-pending" in cmd and ck == "dispatch:t-legacy:attempt:1":
                if "--origin" in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 1, json.dumps({"creation": {"status": "conflict"}}), "facts mismatch",
                    )
                legacy_reconciled.append(cmd)
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "worktree": {"id": "wt-legacy"},
                        "creation": {"version": 1, "status": "complete", "replayed": True},
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "version": 1,
                    "worktree": {
                        "id": "wt-paired",
                        "machine": "host-a",
                        "path": "/tmp/wt-paired",
                        "pair_id": "wt-paired",
                        "pair_kind": "worktree",
                        "pair_role": "harness",
                        "pair_ref": "host-a/knowledge-repo/wt-paired-k",
                    },
                }),
                "",
            )
        if "rehydrate" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("rehydrate") + 1]
            dehydrated_state.discard((proj, wt_id))
            rehydrated.append((proj, wt_id))
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"complete": True, "state": "hydrated"}), "",
            )
        if "finalize" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            assert "--abandon" not in cmd
            if (proj, wt_id) in dehydrated_state:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"success": False, "error": "checkout-dehydrated"}),
                    "checkout-dehydrated: run rehydrate before finalize",
                )
            if wt_id in {"wt-paired", "wt-cold-restart", "wt-dehyd", "wt-remote-pair"} and ("knowledge-repo", f"{wt_id}-k") not in finalized:
                return subprocess.CompletedProcess(
                    cmd,
                    1,
                    json.dumps({"success": False, "error": "held_claims"}),
                    "paired knowledge worktree must be finalized first",
                )
            finalized.append((proj, wt_id))
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"success": True, "status": "finalized"}) + "\nDone.\n", "",
            )
        if "dehydrate" in cmd:
            if "--capabilities" in cmd:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "automatic_paired_dehydrate": supports_auto_paired_dehydrate[0],
                        "paired_rehydrate": supports_paired_rehydrate[0],
                    }),
                    "",
                )
            dehydrated_cmds.append(cmd)
            assert "--automatic" in cmd and "--paired" in cmd
            if fail_paired_dehydrate[0]:
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({"complete": True, "paired": {"complete": False, "code": "dirty"}}),
                    "",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({"complete": True, "state": "dehydrated", "paired": {"complete": True, "state": "dehydrated"}}),
                "",
            )
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    auth = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"],
        runner=_runner,
        no_pair=False,
        supervisor_id="declared:repo:example:review-workers",
    )
    wt = auth.ensure_workspace(
        repo="my-project", task_id="task-123", dedup_key="dispatch:task-123:attempt:2",
    )
    assert wt == "wt-paired"
    create_cmd = seen[0]
    assert create_cmd[create_cmd.index("--origin") + 1] == "delegate"
    assert create_cmd[create_cmd.index("--interface") + 1] == "acp"
    assert create_cmd[create_cmd.index("--dispatch-task-id") + 1] == "task-123"
    assert create_cmd[create_cmd.index("--dispatch-reservation-key") + 1] == "dispatch:task-123:attempt:2"
    assert create_cmd[create_cmd.index("--dispatch-attempt") + 1] == "2"
    assert create_cmd[create_cmd.index("--dispatch-driver") + 1] == "core-v2"
    assert create_cmd[create_cmd.index("--dispatch-supervisor") + 1] == "declared:repo:example:review-workers"

    # Pre-upgrade creation key conflict in ensure_workspace recovers existing legacy allocation.
    assert auth.ensure_workspace(
        repo="my-project", task_id="t-legacy-alloc", dedup_key="dispatch:t-legacy-alloc:attempt:1",
    ) == "wt-legacy-alloc"

    # Older worktrees runtime without automatic_paired_dehydrate skips safely without invoking dehydrate.
    supports_auto_paired_dehydrate[0] = False
    auth._hydration_caps_cache = None
    assert auth.dehydrate_workspace("wt-paired", task_id="task-123", repo="my-project") is False
    assert dehydrated_cmds == []

    # Capable runtime invokes `--automatic --paired` and requires both members to succeed.
    supports_auto_paired_dehydrate[0] = True
    auth._hydration_caps_cache = None
    fail_paired_dehydrate[0] = True
    assert auth.dehydrate_workspace("wt-paired", task_id="task-123", repo="my-project") is False
    fail_paired_dehydrate[0] = False
    assert auth.dehydrate_workspace("wt-paired", task_id="task-123", repo="my-project") is True
    assert len(dehydrated_cmds) == 2

    # Releasing a paired workspace finalizes both members AND runs `cleanup --paired`;
    # if physical paired cleanup fails, the cleanup obligation is retained (returns False).
    fail_paired_cleanup[0] = True
    assert auth.release_workspace("wt-paired", task_id="task-123", repo="my-project") is False
    assert finalized == [("knowledge-repo", "wt-paired-k"), ("my-project", "wt-paired")]
    assert paired_cleaned == []
    fail_paired_cleanup[0] = False
    assert auth.release_workspace("wt-paired", task_id="task-123", repo="my-project") is True
    assert ("my-project", "wt-paired") in paired_cleaned

    # Machine-renamed pair with provider-verified `local_pair` succeeds cleanly!
    assert auth.release_workspace("wt-renamed", task_id="task-ren", repo="my-project") is True
    assert ("knowledge-repo", "wt-renamed-k") in finalized
    assert ("my-project", "wt-renamed") in paired_cleaned

    # Remote pair_ref machine mismatch is refused (never finalizes an unrelated local worktree).
    assert auth.release_workspace("wt-remote-pair", task_id="task-rem", repo="my-project") is False
    assert ("knowledge-repo", "wt-remote-pair-k") not in finalized

    # Abandoned dehydrated paired workspace rehydrates both members cleanly before finalizing.
    assert auth.release_workspace("wt-dehyd", task_id="task-dehyd", repo="my-project") is True
    assert ("my-project", "wt-dehyd") in rehydrated
    assert ("knowledge-repo", "wt-dehyd-k") in rehydrated
    assert ("knowledge-repo", "wt-dehyd-k") in finalized
    assert ("my-project", "wt-dehyd") in finalized

    # After restart (empty _pair_map), release_workspace recovers pair_ref via `record --worktree-id`.
    auth._pair_map.clear()
    assert auth.release_workspace("wt-cold-restart", task_id="task-124", repo="my-project") is True
    assert ("knowledge-repo", "wt-cold-restart-k") in finalized
    assert ("my-project", "wt-cold-restart") in finalized

    # Reconciling a pre-fix pending creation key falls back cleanly to legacy reconcile argv.
    assert auth.release_workspace_by_dedup_key(
        "dispatch:t-legacy:attempt:1", task_id="t-legacy", repo="my-project",
    ) is True
    assert len(legacy_reconciled) == 1
    assert "--origin" not in legacy_reconciled[0]
    assert ("my-project", "wt-legacy") in finalized


def test_supervisor_v2_dehydrates_parked_suspended_workspace_after_one_hour(tmp_path: Path) -> None:
    """SupervisorV2 bounds dehydration per cycle and re-enables dehydration after resume."""
    from agent_dispatch.core_v2 import BridgeSessionRef, BridgeSessionStatus, SupervisorV2, TaskStoreV2

    class _FakeBridge:
        def ensure_session(self, **_kw: Any) -> BridgeSessionRef:
            return BridgeSessionRef(session_id="sid-1", state="idle")

        def get_session_status(self, sid: str) -> BridgeSessionStatus:
            return BridgeSessionStatus(session_id=sid, state="stopped")

        def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
            _ = (bridge_session_id, dedup_key)

        def stop_session_by_dedup_key(
            self, dedup_key: str, *, stop_dedup_key: str,
        ) -> bool:
            _ = (dedup_key, stop_dedup_key)
            return True

    class _FakeWorkspaces:
        def __init__(self) -> None:
            self.dehydrated: list[tuple[str, str, str | None, float | None]] = []

        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id, dedup_key)
            return "wt-susp-1"

        def release_workspace(self, worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            _ = (worktree_id, task_id, repo)
            return True

        def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str, repo: str | None = None) -> bool:
            _ = (dedup_key, task_id, repo)
            return True

        def dehydrate_workspace(
            self,
            worktree_id: str,
            *,
            task_id: str,
            repo: str | None = None,
            timeout_budget_s: float | None = None,
        ) -> bool:
            self.dehydrated.append((worktree_id, task_id, repo, timeout_budget_s))
            return True

    store = TaskStoreV2(tmp_path / "tasks.db")
    try:
        t1 = store.create_task(
            title="Long suspended review 1", prompt="Review PR 1", repo="org/repo", now=1000.0,
        ).task
        store.claim_next("sup-1", lease_seconds=600.0, now=1001.0)
        att1 = store.attach_session(t1.id, bridge_session_id="sid-1", worktree_id="wt-susp-1", now=1002.0)
        store.start_task(t1.id, "sup-1", now=1003.0)
        store.suspend_task(t1.id, "sup-1", reason="waiting_on_pr", expected_attempt=1, now=1010.0)
        store.mark_suspended_parked(t1.id, expected_attempt=1, now=1010.0)

        t2 = store.create_task(
            title="Long suspended review 2", prompt="Review PR 2", repo="org/repo", now=1000.0,
        ).task
        store.claim_next("sup-1", lease_seconds=600.0, now=1004.0)
        store.attach_session(t2.id, bridge_session_id="sid-2", worktree_id="wt-susp-2", now=1005.0)
        store.start_task(t2.id, "sup-1", now=1006.0)
        store.suspend_task(t2.id, "sup-1", reason="waiting_on_pr", expected_attempt=1, now=1010.0)
        store.mark_suspended_parked(t2.id, expected_attempt=1, now=1010.0)

        ws = _FakeWorkspaces()
        sup = SupervisorV2(
            store=store,
            bridge=_FakeBridge(),
            workspaces=ws,
            supervisor_id="sup-1",
            suspended_dehydrate_after_seconds=3600.0,
            max_dehydrations_per_cycle=1,
            dehydration_cycle_budget_seconds=12.0,
        )
        # Before 1 hour: do not dehydrate.
        sup.run_cycle(now=1010.0 + 3599.0)
        assert ws.dehydrated == []

        # Cycle 1 at >= 1 hour: bounded to 1 dehydration per cycle with remaining budget passed!
        sup.run_cycle(now=1010.0 + 3600.0)
        assert len(ws.dehydrated) == 1
        assert ws.dehydrated[0][0] == "wt-susp-1"
        assert ws.dehydrated[0][3] is not None and 0.0 < ws.dehydrated[0][3] <= 12.0

        # Cycle 2 rotates fairly and dehydrates the second workspace.
        sup.run_cycle(now=1010.0 + 3605.0)
        assert [row[0] for row in ws.dehydrated] == ["wt-susp-1", "wt-susp-2"]

        # Cycle 3 does not redundantly re-dehydrate either workspace.
        sup.run_cycle(now=1010.0 + 7200.0)
        assert len(ws.dehydrated) == 2

        # Clearing dehydration marker on resume allows a later >1h suspension to dehydrate again.
        sup._dehydrated_attachments.discard(att1.id)
        sup.run_cycle(now=1010.0 + 7205.0)
        assert [row[0] for row in ws.dehydrated] == ["wt-susp-1", "wt-susp-2", "wt-susp-1"]

        # Slow deferred cleanup (20s > 12s dehydration budget) must NOT starve dehydration!
        mono_box = {"t": 5000.0}
        store.enqueue_workspace_cleanup("wt-slow-cleanup", task_id="t-slow", now=1010.0 + 7210.0)
        orig_release = ws.release_workspace

        def _slow_release(worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            mono_box["t"] += 20.0
            return orig_release(worktree_id, task_id=task_id, repo=repo)

        ws.release_workspace = _slow_release  # type: ignore[method-assign]
        sup_slow = SupervisorV2(
            store=store,
            bridge=_FakeBridge(),
            workspaces=ws,
            supervisor_id="sup-1",
            suspended_dehydrate_after_seconds=3600.0,
            max_dehydrations_per_cycle=1,
            dehydration_cycle_budget_seconds=12.0,
            monotonic_clock=lambda: mono_box["t"],
        )
        before_dehyd = len(ws.dehydrated)
        sup_slow.run_cycle(now=1010.0 + 7220.0)
        assert len(ws.dehydrated) == before_dehyd + 1
        assert ws.dehydrated[-1][3] is not None and ws.dehydrated[-1][3] == pytest.approx(12.0)
    finally:
        store.close()


def test_worktrees_pair_discovery_retries_after_runtime_upgrade_and_rejects_missing_machine(
    tmp_path: Path,
) -> None:
    """Upgrading an older runtime that omitted pair_ref invalidates cached negative lookups,
    and missing machine identity fails closed rather than finalizing an unverified local sibling."""
    bin_path = tmp_path / "fake-aw.bin"
    bin_path.write_text("v1", encoding="utf-8")
    runtime_upgraded = [False]
    wt_upg_dir = tmp_path / "wt-upg-checkout"
    wt_upg_dir.mkdir()
    wt_upg_dehydrated = [False]
    finalized: list[tuple[str, str]] = []
    rehydrate_calls: list[str] = []

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        if "record" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if not runtime_upgraded[0]:
                # Older runtime omits pair_ref completely.
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"ok": True, "worktree": {"id": wt_id}}), "",
                )
            if wt_id == "wt-no-machine":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "pair_id": wt_id,
                            "pair_kind": "worktree",
                            "pair_role": "harness",
                            "pair_ref": "other-host/knowledge-repo/wt-no-machine-k",
                        },
                    }),
                    "",
                )
            if proj == "knowledge-repo":
                base = wt_id[:-2]
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "machine": "host-a",
                            "pair_id": base,
                            "pair_kind": "worktree",
                            "pair_role": "knowledge",
                            "pair_ref": f"host-a/my-project/{base}",
                        },
                    }),
                    "",
                )
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "ok": True,
                    "worktree": {
                        "id": wt_id,
                        "machine": "host-a",
                        "pair_id": wt_id,
                        "pair_kind": "worktree",
                        "pair_role": "harness",
                        "pair_ref": f"host-a/knowledge-repo/{wt_id}-k",
                    },
                }),
                "",
            )
        if "list" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                0,
                json.dumps({
                    "worktrees": [
                        {
                            "id": "wt-upg",
                            "path": str(wt_upg_dir),
                            "pair_id": "wt-upg",
                            "pair_role": "harness",
                            "pair_kind": "worktree",
                            **({"hydration_state": "dehydrated"} if wt_upg_dehydrated[0] else {}),
                        },
                        {
                            "id": "wt-legacy-unpaired",
                            "path": str(tmp_path / "wt-legacy-unpaired"),
                        },
                    ],
                }),
                "",
            )
        if "cleanup" in cmd and "--paired" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            finalized.append(("cleanup-paired", f"{proj}/{wt_id}"))
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"ok": True, "removed": True, "worktree_id": wt_id}), "",
            )
        if "rehydrate" in cmd:
            wt_id = cmd[cmd.index("rehydrate") + 1]
            rehydrate_calls.append(wt_id)
            if wt_id == "wt-upg" and not wt_upg_dehydrated[0]:
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"code": "not-dehydrated", "complete": False}), "",
                )
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"complete": True, "state": "hydrated"}), "")
        if "dehydrate" in cmd and "--capabilities" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"paired_rehydrate": False, "automatic_paired_dehydrate": False}), "",
            )
        if "finalize" in cmd:
            proj = cmd[cmd.index("-p") + 1]
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if wt_id in {"wt-upg", "wt-no-machine"} and ("knowledge-repo", f"{wt_id}-k") not in finalized:
                return subprocess.CompletedProcess(cmd, 1, json.dumps({"success": False}), "pair held")
            finalized.append((proj, wt_id))
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"success": True}), "")
        return subprocess.CompletedProcess(cmd, 1, "", "unexpected")

    auth = WorktreesWorkspaceAuthority(launch_prefix=[str(bin_path)], runner=_runner)
    # 1. Older runtime omits pair_ref/local_pair:
    #    - release_workspace retains cleanup obligation (False) until upgraded;
    #    - rehydrate_workspace ALLOWS resuming an already-hydrated paired workspace (not-dehydrated)
    #      so Dispatch-only upgrades never block existing tasks, while STILL REFUSING (False) if
    #      the harness was actually dehydrated and its sibling cannot be resolved!
    assert auth.release_workspace("wt-upg", task_id="t1", repo="my-project") is False
    assert finalized == []
    wt_upg_dehydrated[0] = False
    assert auth.rehydrate_workspace("wt-upg", task_id="t1", repo="my-project") is True
    # When dehydrated on a rolled-back legacy runtime, rehydrate_workspace refuses BEFORE
    # restoring the harness alone, so retries and restarts STILL refuse until upgraded!
    wt_upg_dehydrated[0] = True
    rehydrate_calls.clear()
    assert auth.rehydrate_workspace("wt-upg", task_id="t1", repo="my-project") is False
    assert auth.rehydrate_workspace("wt-upg", task_id="t1", repo="my-project") is False
    assert rehydrate_calls == []
    assert auth.rehydrate_workspace("wt-legacy-unpaired", task_id="t-unp", repo="my-project") is True
    no_pair_auth = WorktreesWorkspaceAuthority(
        launch_prefix=[str(bin_path)], runner=_runner, no_pair=True,
    )
    assert no_pair_auth.rehydrate_workspace("wt-legacy-unpaired", task_id="t-np", repo="my-project") is True

    # 2. Runtime binary upgraded in place -> next retry rediscovers pair_ref, finalizes both,
    #    and physically removes via cleanup --paired without restarting the adapter!
    runtime_upgraded[0] = True
    bin_path.write_text("v2-with-pair-ref", encoding="utf-8")
    assert auth.release_workspace("wt-upg", task_id="t1", repo="my-project") is True
    assert finalized == [
        ("knowledge-repo", "wt-upg-k"),
        ("my-project", "wt-upg"),
        ("cleanup-paired", "my-project/wt-upg"),
    ]

    # 3. Record missing machine identity fails closed (never finalizes local companion).
    assert auth.release_workspace("wt-no-machine", task_id="t2", repo="my-project") is False
    assert ("knowledge-repo", "wt-no-machine-k") not in finalized


def test_supervisor_v2_rehydrates_parked_workspace_before_waking_and_on_abandon_cleanup(
    tmp_path: Path,
) -> None:
    """Waking a dehydrated suspended task rehydrates before Bridge resume (even after restart)
    and fails closed without calling resume_session if rehydration fails; abandoning cleans up."""
    from agent_dispatch.core_v2 import BridgeSessionRef, BridgeSessionStatus, SupervisorV2, TaskStoreV2

    events: list[str] = []
    rehydrate_ok = [False]

    class _WakeBridge:
        def ensure_session(self, **_kw: Any) -> BridgeSessionRef:
            return BridgeSessionRef(session_id="sid-wake", state="idle")

        def get_session_status(self, sid: str) -> BridgeSessionStatus:
            return BridgeSessionStatus(session_id=sid, state="stopped")

        def resume_session(self, sid: str, **_kw: Any) -> BridgeSessionRef:
            events.append(f"resume:{sid}")
            return BridgeSessionRef(session_id=sid, state="idle")

        def submit_prompt(
            self, sid: str, prompt: str, *, idempotency_key: str, **_kw: Any,
        ) -> str:
            _ = (prompt, idempotency_key)
            events.append(f"submit:{sid}")
            return sid

        def stop_session(self, bridge_session_id: str, *, dedup_key: str) -> None:
            _ = (bridge_session_id, dedup_key)

        def stop_session_by_dedup_key(self, dedup_key: str, *, stop_dedup_key: str) -> bool:
            _ = (dedup_key, stop_dedup_key)
            return True

    class _WakeWorkspaces:
        def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
            _ = (repo, task_id, dedup_key)
            return "wt-wake"

        def dehydrate_workspace(
            self, worktree_id: str, *, task_id: str, repo: str | None = None,
            timeout_budget_s: float | None = None,
        ) -> bool:
            _ = (task_id, repo, timeout_budget_s)
            events.append(f"dehydrate:{worktree_id}")
            return True

        def rehydrate_workspace(
            self, worktree_id: str, *, task_id: str, repo: str | None = None,
            timeout_budget_s: float | None = None,
        ) -> bool:
            _ = (task_id, repo, timeout_budget_s)
            events.append(f"rehydrate:{worktree_id}:{rehydrate_ok[0]}")
            return rehydrate_ok[0]

        def release_workspace(self, worktree_id: str, *, task_id: str, repo: str | None = None) -> bool:
            _ = (task_id, repo)
            events.append(f"release:{worktree_id}")
            return True

        def release_workspace_by_dedup_key(
            self, dedup_key: str, *, task_id: str, repo: str | None = None,
        ) -> bool:
            _ = (dedup_key, task_id, repo)
            return True

    store = TaskStoreV2(tmp_path / "wake.db")
    try:
        t = store.create_task(
            title="Wake test", prompt="Review", repo="org/repo", dedup_key="pr-wake-1", now=100.0,
        ).task
        store.claim_next("sup-1", lease_seconds=600.0, now=101.0)
        store.attach_session(t.id, bridge_session_id="sid-wake", worktree_id="wt-wake", now=102.0)
        store.start_task(t.id, "sup-1", now=103.0)
        store.suspend_task(t.id, "sup-1", reason="waiting_on_pr", expected_attempt=1, now=110.0)
        store.mark_suspended_parked(t.id, expected_attempt=1, now=110.0)

        ws = _WakeWorkspaces()
        bridge = _WakeBridge()
        sup1 = SupervisorV2(
            store=store, bridge=bridge, workspaces=ws, supervisor_id="sup-1",
            suspended_dehydrate_after_seconds=3600.0,
        )
        sup1.run_cycle(now=3720.0)
        assert events == ["dehydrate:wt-wake"]

        # Wake the task on a FRESH SupervisorV2 instance (simulating supervisor restart!).
        woke = store.update_or_wake_task(
            repo="org/repo", dedup_key="pr-wake-1", steer_body="Author pushed fixes", now=3800.0,
        )
        assert woke is not None and woke.action == "woke_suspended"
        sup2 = SupervisorV2(
            store=store, bridge=bridge, workspaces=ws, supervisor_id="sup-1",
            suspended_dehydrate_after_seconds=3600.0,
        )
        # First attempt: rehydrate fails -> MUST NOT call resume_session!
        rep_fail = sup2.run_cycle(now=3801.0)
        assert rep_fail.resumed_tasks == []
        assert events == ["dehydrate:wt-wake", "rehydrate:wt-wake:False"]

        # Second attempt: rehydrate succeeds -> rehydrate runs BEFORE resume_session + submit!
        rehydrate_ok[0] = True
        rep_ok = sup2.run_cycle(now=3810.0)
        assert rep_ok.resumed_tasks == [t.id]
        assert events == [
            "dehydrate:wt-wake",
            "rehydrate:wt-wake:False",
            "rehydrate:wt-wake:True",
            "resume:sid-wake",
            "submit:sid-wake",
        ]

        # Suspend -> dehydrate -> abandon -> cleanup runs release_workspace cleanly.
        cur_t = store.get_task(t.id)
        assert cur_t is not None
        store.suspend_task(t.id, "sup-1", reason="waiting", expected_attempt=cur_t.attempt, now=4000.0)
        store.mark_suspended_parked(t.id, expected_attempt=cur_t.attempt, now=4000.0)
        sup2.run_cycle(now=7605.0)
        assert events[-1] == "dehydrate:wt-wake"
        store.abandon_task(t.id, now=7610.0)
        sup2.run_cycle(now=7615.0)
        assert events[-1] == "release:wt-wake"
    finally:
        store.close()


def test_legacy_not_dehydrated_verifies_checkout_dir_and_partial_paired_cleanup_retries_directly(
    tmp_path: Path,
) -> None:
    """Legacy `not-dehydrated` must verify the authoritative checkout dir exists (failing
    closed when missing), and already-finalized pairs whose harness was removed before a
    companion-removal failure must retry `cleanup --paired` directly without sibling finalize."""
    present_wt = tmp_path / "wt-present"
    present_wt.mkdir()
    missing_wt = tmp_path / "wt-missing"  # intentionally absent!
    pair_har_wt = tmp_path / "wt-pair-har"
    pair_har_wt.mkdir()
    pair_sib_wt = tmp_path / "wt-pair-sib"  # intentionally absent to test missing paired sibling!

    statuses: dict[tuple[str, str], str] = {
        ("my-project", "wt-partial"): "active",
        ("knowledge-repo", "wt-partial-k"): "active",
    }
    harness_removed = [False]
    cleanup_attempts = [0]
    calls: list[tuple[str, str, str]] = []

    def _runner(argv: Sequence[str], _timeout: float) -> subprocess.CompletedProcess[str]:
        cmd = list(argv)
        proj = cmd[cmd.index("-p") + 1] if "-p" in cmd else ""
        if "dehydrate" in cmd and "--capabilities" in cmd:
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"paired_rehydrate": False, "automatic_paired_dehydrate": False}), "",
            )
        if "record" in cmd:
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            if wt_id == "wt-present":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"ok": True, "worktree": {"id": wt_id, "path": str(present_wt), "local_pair": None}}), "",
                )
            if wt_id == "wt-missing":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"ok": True, "worktree": {"id": wt_id, "path": str(missing_wt), "local_pair": None}}), "",
                )
            if wt_id == "wt-pair-har":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "path": str(pair_har_wt),
                            "local_pair": {"verified": True, "project": "knowledge-repo", "worktree_id": "wt-pair-sib"},
                        },
                    }), "",
                )
            if wt_id == "wt-pair-sib":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({"ok": True, "worktree": {"id": wt_id, "path": str(pair_sib_wt), "local_pair": None}}), "",
                )
            if wt_id == "wt-partial":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "status": statuses[("my-project", "wt-partial")],
                            "local_pair": {"verified": True, "project": "knowledge-repo", "worktree_id": "wt-partial-k"},
                        },
                    }), "",
                )
            if wt_id == "wt-partial-k":
                return subprocess.CompletedProcess(
                    cmd, 0, json.dumps({
                        "ok": True,
                        "worktree": {
                            "id": wt_id,
                            "status": statuses[("knowledge-repo", "wt-partial-k")],
                            "local_pair": None,
                        },
                    }), "",
                )
        if "rehydrate" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, json.dumps({"code": "not-dehydrated", "complete": False}), "",
            )
        if "finalize" in cmd:
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            calls.append(("finalize", proj, wt_id))
            if wt_id == "wt-partial-k" and harness_removed[0]:
                # Simulate mutation admission rejecting sibling finalize once parent harness is gone!
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"success": False, "error": "parent-absent"}), "parent checkout absent",
                )
            statuses[(proj, wt_id)] = "finalized"
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"success": True, "status": "finalized"}), "")
        if "cleanup" in cmd and "--paired" in cmd:
            wt_id = cmd[cmd.index("--worktree-id") + 1]
            calls.append(("cleanup-paired", proj, wt_id))
            cleanup_attempts[0] += 1
            if cleanup_attempts[0] == 1:
                # Harness removed, companion removal fails (leaving retained receipt).
                harness_removed[0] = True
                return subprocess.CompletedProcess(
                    cmd, 1, json.dumps({"ok": False, "error": "companion-remove-failed"}), "locked",
                )
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"ok": True, "removed": True, "worktree_id": wt_id}), "",
            )
        return subprocess.CompletedProcess(cmd, 1, "", f"unexpected: {cmd}")

    auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)

    # 1. Legacy not-dehydrated: present checkout succeeds, missing checkout fails closed!
    assert auth.rehydrate_workspace("wt-present", task_id="t1", repo="my-project") is True
    assert auth.rehydrate_workspace("wt-missing", task_id="t2", repo="my-project") is False
    # Paired legacy fallback: harness present but sibling missing -> fails closed!
    assert auth.rehydrate_workspace("wt-pair-har", task_id="t3", repo="my-project") is False
    pair_sib_wt.mkdir()
    assert auth.rehydrate_workspace("wt-pair-har", task_id="t3", repo="my-project") is True

    # 2. Partial paired cleanup (harness removed, companion failed) -> retry skips finalize and
    #    calls `cleanup --paired` directly so the retained receipt authorizes recovery!
    assert auth.release_workspace("wt-partial", task_id="t4", repo="my-project") is False
    assert calls == [
        ("finalize", "knowledge-repo", "wt-partial-k"),
        ("finalize", "my-project", "wt-partial"),
        ("cleanup-paired", "my-project", "wt-partial"),
    ]
    calls.clear()
    assert auth.release_workspace("wt-partial", task_id="t4", repo="my-project") is True
    assert calls == [("cleanup-paired", "my-project", "wt-partial")]


def test_worktrees_lifecycle_operations_use_release_timeout_and_respect_budget(
    tmp_path: Path,
) -> None:
    """finalize, cleanup --paired, dehydrate, and rehydrate use _RELEASE_TIMEOUT_S (180s),
    respect caller timeout_budget_s, and leave read-only record lookups on _DEFAULT_TIMEOUT_S."""
    from agent_dispatch.core_v2.worktree_adapter import (
        _DEFAULT_TIMEOUT_S,
        _RELEASE_TIMEOUT_S,
        WorktreesWorkspaceAuthority,
    )

    seen: list[tuple[str, float]] = []

    def _runner(argv: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
        if "record" in argv:
            seen.append(("record", timeout_s))
            wt_id = argv[argv.index("--worktree-id") + 1]
            if wt_id == "wt-pair":
                wt_obj = {
                    "id": wt_id,
                    "status": "active",
                    "local_pair": {
                        "verified": True,
                        "project": "knowledge-repo",
                        "worktree_id": "wt-pair-k",
                    },
                }
            else:
                wt_obj = {"id": wt_id, "status": "active"}
            return subprocess.CompletedProcess(argv, 0, json.dumps({"worktree": wt_obj}), "")
        if "finalize" in argv:
            seen.append(("finalize", timeout_s))
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"success": True, "status": "finalized"}), ""
            )
        if "cleanup" in argv:
            seen.append(("cleanup-paired", timeout_s))
            return subprocess.CompletedProcess(
                argv, 0, json.dumps({"ok": True, "removed": True}), ""
            )
        if "dehydrate" in argv and "--capabilities" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"automatic_paired_dehydrate": True, "paired_rehydrate": True}),
                "",
            )
        if "dehydrate" in argv:
            seen.append(("dehydrate", timeout_s))
            return subprocess.CompletedProcess(
                argv,
                0,
                json.dumps({"complete": True, "paired": {"complete": True}}),
                "",
            )
        if "rehydrate" in argv:
            seen.append(("rehydrate", timeout_s))
            return subprocess.CompletedProcess(argv, 0, json.dumps({"already": False}), "")
        return subprocess.CompletedProcess(argv, 1, "", "unexpected")

    auth = WorktreesWorkspaceAuthority(launch_prefix=["agent-worktrees"], runner=_runner)
    assert _RELEASE_TIMEOUT_S > _DEFAULT_TIMEOUT_S
    assert auth.release_workspace("wt-pair", task_id="t1", repo="my-project") is True
    assert auth.dehydrate_workspace("wt-pair", task_id="t1", repo="my-project") is True
    assert auth.rehydrate_workspace("wt-pair", task_id="t1", repo="my-project") is True

    by_op: dict[str, list[float]] = {}
    for op, timeout_s in seen:
        by_op.setdefault(op, []).append(timeout_s)
    assert by_op["record"] and all(t == _DEFAULT_TIMEOUT_S for t in by_op["record"])
    assert by_op["finalize"] == [_RELEASE_TIMEOUT_S, _RELEASE_TIMEOUT_S]
    assert by_op["cleanup-paired"] == [_RELEASE_TIMEOUT_S]
    assert by_op["dehydrate"] == [_RELEASE_TIMEOUT_S]
    assert by_op["rehydrate"] == [_RELEASE_TIMEOUT_S]

    # Caller timeout_budget_s still caps lifecycle subprocesses below _RELEASE_TIMEOUT_S.
    seen.clear()
    assert (
        auth.dehydrate_workspace(
            "wt-pair", task_id="t2", repo="my-project", timeout_budget_s=95.0,
        )
        is True
    )
    assert any(op == "dehydrate" and t <= 95.0 and t > _DEFAULT_TIMEOUT_S for op, t in seen)

    # Explicit release_timeout_s overrides the default lifecycle timeout.
    seen.clear()
    custom = WorktreesWorkspaceAuthority(
        launch_prefix=["agent-worktrees"], runner=_runner, release_timeout_s=240.0,
    )
    assert custom.rehydrate_workspace("wt-pair", task_id="t3", repo="my-project") is True
    assert any(op == "rehydrate" and t == 240.0 for op, t in seen)


def test_supervisor_v2_omitted_budget_defaults_reach_workspace_authority_and_overrides_win(
    tmp_path: Path,
) -> None:
    """Omitting cleanup/dehydration budgets on SupervisorV2 applies the platform defaults
    and forwards them to the workspace authority, while explicit overrides still win."""
    import sys

    from agent_dispatch.core_v2.store import TaskStoreV2
    from agent_dispatch.core_v2.supervisor import (
        DEFAULT_WORKSPACE_KEY_CLEANUP_BUDGET_SECONDS,
        BridgeSessionRef,
        BridgeSessionStatus,
        SupervisorV2,
    )
    from agent_dispatch.core_v2.supervisor_dehydration import (
        DEFAULT_DEHYDRATION_CYCLE_BUDGET_SECONDS,
    )

    expected_cleanup = 180.0 if sys.platform == "win32" else 20.0
    expected_dehydrate = 120.0 if sys.platform == "win32" else 15.0
    assert DEFAULT_WORKSPACE_KEY_CLEANUP_BUDGET_SECONDS == expected_cleanup
    assert DEFAULT_DEHYDRATION_CYCLE_BUDGET_SECONDS == expected_dehydrate

    class _NoopBridge:
        def ensure_session(self, **_kw: Any) -> BridgeSessionRef:
            raise AssertionError("unused")

        def get_session_status(self, _sid: str) -> BridgeSessionStatus | None:
            return BridgeSessionStatus(session_id=_sid, state="stopped")

        def stop_session(self, _sid: str, *, dedup_key: str) -> None:
            return None

        def stop_session_by_dedup_key(self, _dk: str, *, stop_dedup_key: str) -> bool:
            return True

    class _RecordingWorkspaces:
        def __init__(self) -> None:
            self.key_budgets: list[float | None] = []
            self.dehyd_budgets: list[float | None] = []

        def ensure_workspace(self, **_kw: Any) -> str:
            raise AssertionError("unused")

        def release_workspace(self, _wt: str, *, task_id: str, repo: str | None = None) -> bool:
            return True

        def release_workspace_by_dedup_key(
            self,
            _dk: str,
            *,
            task_id: str,
            repo: str | None = None,
            timeout_budget_s: float | None = None,
        ) -> bool:
            self.key_budgets.append(timeout_budget_s)
            return True

        def dehydrate_workspace(
            self,
            _wt: str,
            *,
            task_id: str,
            repo: str | None = None,
            timeout_budget_s: float | None = None,
        ) -> bool:
            self.dehyd_budgets.append(timeout_budget_s)
            return True

    def _run_once(
        *,
        db_name: str,
        key_override: float | None,
        dehyd_override: float | None,
    ) -> _RecordingWorkspaces:
        store = TaskStoreV2(tmp_path / db_name)
        try:
            task = store.create_task(repo="my-project", prompt="review", now=1000.0).task
            claimed = store.claim_next("sup-1", lease_seconds=60.0, now=1001.0)
            assert claimed is not None
            store.attach_session(
                task.id,
                bridge_session_id="sid-1",
                worktree_id="wt-1",
                now=1002.0,
            )
            store.start_task(task.id, "sup-1", now=1003.0)
            store.suspend_task(task.id, "sup-1", reason="wait", expected_attempt=1, now=1005.0)
            store.mark_suspended_parked(task.id, expected_attempt=1, now=1006.0)

            t_key = store.create_task(repo="my-project", prompt="key-cleanup", now=1007.0).task
            claimed_key = store.claim_next("sup-1", lease_seconds=60.0, now=1008.0)
            assert claimed_key is not None and claimed_key.id == t_key.id
            store.yield_claimed_attempt(
                t_key.id,
                "sup-1",
                expected_attempt=claimed_key.attempt,
                retry_after=0.0,
                preserve_pending=True,
                launch_attempted=False,
                note="ws_timeout",
                now=1009.0,
            )
            store.abandon_task(t_key.id, now=1010.0)

            ws = _RecordingWorkspaces()
            sup_kwargs: dict[str, Any] = {
                "store": store,
                "bridge": _NoopBridge(),
                "workspaces": ws,
                "supervisor_id": "sup-1",
                "monotonic_clock": lambda: 5000.0,
            }
            if key_override is not None:
                sup_kwargs["workspace_key_cleanup_budget_seconds"] = key_override
            if dehyd_override is not None:
                sup_kwargs["dehydration_cycle_budget_seconds"] = dehyd_override
            sup = SupervisorV2(**sup_kwargs)
            sup.run_cycle(now=1006.0 + 3600.0)
            return ws
        finally:
            store.close()

    ws_default = _run_once(db_name="defaults.db", key_override=None, dehyd_override=None)
    assert ws_default.key_budgets == [pytest.approx(expected_cleanup)]
    assert ws_default.dehyd_budgets == [pytest.approx(expected_dehydrate)]

    ws_override = _run_once(db_name="overrides.db", key_override=42.0, dehyd_override=33.0)
    assert ws_override.key_budgets == [pytest.approx(42.0)]
    assert ws_override.dehyd_budgets == [pytest.approx(33.0)]


def test_http_bridge_client_uses_create_timeout_for_session_creation_and_resume() -> None:
    """Creation and in-place resume use create_timeout_s while fast endpoints stay on timeout_s."""
    from agent_dispatch.core_v2.bridge_adapter import (
        _CREATE_TIMEOUT_S,
        _DEFAULT_TIMEOUT_S,
    )

    class _FakeResp:
        def __init__(self, status: int, body: dict[str, Any] | None = None) -> None:
            self.status = status
            self._raw = b"" if body is None else json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._raw

        def close(self) -> None:
            return None

    seen: list[tuple[str, str, float]] = []

    def _opener(req: Any, timeout: float) -> _FakeResp:
        path = urllib.parse.urlsplit(req.full_url).path
        seen.append((req.get_method(), path, timeout))
        if path == "/health":
            return _FakeResp(
                200,
                {
                    "status": "ok",
                    "protocol_version": WORKSPACE_CREATION_PROTOCOL_VERSION,
                    "min_protocol_version": 1,
                    "capabilities": {"resume_preferences": 1},
                },
            )
        if path == "/api/v1/sessions/workspace-creations":
            return _FakeResp(201, {"session_id": "br-1", "status": "running"})
        if path == "/api/v1/sessions/br-1/resume":
            return _FakeResp(200, {"session_id": "br-1", "status": "idle"})
        if path == "/api/v1/sessions/br-1":
            if req.get_method() == "DELETE":
                return _FakeResp(204, None)
            return _FakeResp(200, {"session_id": "br-1", "status": "idle"})
        if path == "/api/v1/sessions/br-1/turns":
            return _FakeResp(200, {"session_id": "br-1", "queued": True})
        raise AssertionError(f"unexpected request {req.get_method()} {path}")

    client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:1",
        token="tok",
        http_opener=_opener,
    )
    client.ensure_session(
        dedup_key="dk-1",
        target="worker",
        worktree_id="wt-1",
        prompt="hello",
        task_id="t-1",
    )
    client.get_session_status("br-1")
    client.submit_prompt("br-1", "follow-up")
    client.resume_session("br-1")
    client.stop_session("br-1", dedup_key="stop-1")

    assert seen == [
        ("GET", "/health", _DEFAULT_TIMEOUT_S),
        ("POST", "/api/v1/sessions/workspace-creations", _CREATE_TIMEOUT_S),
        ("GET", "/api/v1/sessions/br-1", _DEFAULT_TIMEOUT_S),
        ("POST", "/api/v1/sessions/br-1/turns", _DEFAULT_TIMEOUT_S),
        ("POST", "/api/v1/sessions/br-1/resume", _CREATE_TIMEOUT_S),
        ("DELETE", "/api/v1/sessions/br-1", _DEFAULT_TIMEOUT_S),
    ]

    # Preference-override resume and explicit create_timeout_s override.
    seen.clear()
    override_client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:1",
        token="tok",
        timeout_s=12.0,
        create_timeout_s=75.0,
        model="gpt-5",
        http_opener=_opener,
    )
    override_client.resume_session("br-1")
    assert seen == [
        ("GET", "/health", 12.0),
        ("POST", "/api/v1/sessions/br-1/resume", 75.0),
    ]

    # Default create_timeout_s never falls below an explicitly larger timeout_s.
    assert _CREATE_TIMEOUT_S == 300.0
    large_client = HttpKeyedBridgeClient(
        base_url="http://127.0.0.1:1",
        token="tok",
        timeout_s=360.0,
        http_opener=_opener,
    )
    assert large_client._create_timeout_s == 360.0





