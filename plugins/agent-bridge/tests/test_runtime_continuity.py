"""Use real native framing with receiver-owned receipt and callback state."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing, suppress
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from zdd import diagnostics, routing
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, read_frame, write_frame
from zdd.private_unix import connect

from agent_bridge.events import EventLog
from agent_bridge import runtime_continuity as continuity
from agent_bridge.runtime_continuity import ContinuityRead, ContinuitySample, serve_continuity_read
from agent_bridge.runtime_controls import RuntimeControls
from agent_bridge.runtime_transfer import _self
from agent_bridge.session_observation_contract import Selection
from agent_bridge.session_status import SessionStatus
from test_acp_current_requests import ask, client
from test_runtime_controls import CapturedFixture, configure, listener, publish
from test_runtime_restore import captured as captured

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux native private channels")

_CLIENT = """
import json, sys, time
from contextlib import closing
from pathlib import Path
from zdd.private_protocol import Deadline, PeerIdentity, read_frame, write_frame
from zdd.private_unix import connect
path = Path(sys.argv[1])
deadline = Deadline(3)
while not path.is_socket():
    time.sleep(deadline.wait_slice())
with closing(connect(path, PeerIdentity(int(sys.argv[2]), sys.argv[3], sys.argv[4]), deadline)) as channel:
    write_frame(channel, {"operation": "observe-continuity"}, deadline)
    print(json.dumps(read_frame(channel, deadline)))
"""


@pytest.mark.parametrize("case", [
    "match", "other-peer", "wire-target", "stale-route", "foreign-receipt", "remote", "cancel",
    "delayed-receipt", "route-during-receipt", "rejected-receipt", "missing-peer", "replaced-database",
])
def test_native_continuity_binder_uses_exact_owner_and_never_completes_callbacks(
    captured: CapturedFixture, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    async def scenario(root: Path) -> None:
        original_app, origins, capture = captured
        app, origins = configure((original_app, replace(origins, config_root=root / "config"), capture), monkeypatch)
        manager = app.state.session_manager
        owned = client()
        callback = await ask(owned)
        session_id = "original-owner"
        selection = Selection(session_id, "fixture", "worktree", None)
        event_log = EventLog()
        state = SimpleNamespace(
            session_id=session_id, acp_session_id=owned.acp_session_id, client=owned,
            status=SessionStatus.RUNNING, event_log=event_log,
            target=SimpleNamespace(
                project=selection.project, worktree_id=selection.worktree_id, type="ssh" if case == "remote" else "local",
            ),
        )
        monkeypatch.setattr(manager, "get_session", lambda sid, *, exact: state if exact and sid == session_id else None)
        message = app.state.db.enqueue_live_message(
            "other-owner" if case == "foreign-receipt" else session_id, "fixture", "private body", time.time(),
        )
        if case == "rejected-receipt":
            app.state.db.execute_write(
                "UPDATE live_messages SET disposition_json=? WHERE id=?",
                (json.dumps({"state": "rejected"}), message),
            )
        if case != "foreign-receipt":
            before = app.state.db.live_message_receipt(session_id, message)
            assert before is not None
            if case == "rejected-receipt":
                assert before["stage"] == "rejected" and before["sdk_accepted_at"] is None
        directory = origins.config_root / "controls"
        directory.mkdir(mode=0o700)
        address = directory / "continuity.sock"
        expected = _self()
        peer = replace(expected, pid=expected.pid + 1) if case == "other-peer" else expected

        def exchange() -> dict[str, object]:
            deadline = Deadline(3)
            while not address.is_socket():
                time.sleep(deadline.wait_slice())
            request: dict[str, object] = {"operation": "observe-continuity"}
            if case == "wire-target":
                request["session_id"] = "other-owner"
            with closing(connect(address, expected, deadline)) as channel:
                write_frame(channel, request, deadline)
                return read_frame(channel, deadline)

        child: asyncio.subprocess.Process | None = None
        moved: tuple[Path, Path, Path] | None = None
        receipt_started, allow_receipt = threading.Event(), threading.Event()
        if case in ("delayed-receipt", "route-during-receipt"):
            query = continuity._read_receipt

            def wait_for_fixture(sample: ContinuitySample, read: ContinuityRead, deadline: Deadline) -> str:
                receipt_started.set()
                assert allow_receipt.wait(2)
                return query(sample, read, deadline)

            monkeypatch.setattr(continuity, "_read_receipt", wait_for_fixture)
        try:
            with listener() as sock:
                controls = RuntimeControls(app, sock, origins)
                active = replace(controls.endpoint(), generation=1)
                route = replace(active, generation=2) if case == "stale-route" else active
                publish(origins.config_root, route)
                monkeypatch.setattr(controls, "identity", lambda: pytest.fail("must not capture credentials"))
                if case == "replaced-database":
                    database = Path(app.state.db.db_path)
                    original = root / "original.db"
                    replacement = root / "copy.db"
                    with closing(sqlite3.connect(replacement)) as copied:
                        app.state.db._get_conn().backup(copied)
                        copied.execute("UPDATE live_messages SET consumed_at=123 WHERE id=?", (message,))
                        copied.commit()
                    database.rename(original)
                    replacement.rename(database)
                    moved = (database, original, replacement)
                if case == "missing-peer":
                    with pytest.raises(PrivateIPCError, match="authority"):
                        await serve_continuity_read(
                            controls, address, peer=cast(PeerIdentity, None), read=ContinuityRead(active, selection, message),
                            timeout=3,
                        )
                    assert not os.path.lexists(address) and not callback.done()
                    return
                if case == "match":
                    child = await asyncio.create_subprocess_exec(
                        sys.executable, "-c", _CLIENT, str(address),
                        str(expected.pid), expected.start_time, expected.principal,
                        env={"PATH": os.defpath, "PYTHONPATH": os.pathsep.join(sys.path), "PYTHONDONTWRITEBYTECODE": "1"},
                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                    )
                    birth = diagnostics.process_start_time(child.pid)
                    assert birth is not None
                    peer = PeerIdentity(child.pid, birth, expected.principal)
                receiver = asyncio.create_task(serve_continuity_read(
                    controls, address, peer=peer, read=ContinuityRead(active, selection, message),
                    timeout=.5 if case == "delayed-receipt" else 3,
                ))
                if case == "cancel":
                    async def wait_for_socket() -> None:
                        while not address.is_socket():
                            await asyncio.sleep(.005)
                    await asyncio.wait_for(wait_for_socket(), 2)
                    receiver.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await receiver
                elif case in ("delayed-receipt", "route-during-receipt"):
                    reader = asyncio.create_task(asyncio.to_thread(exchange))
                    try:
                        async def wait_for_receipt() -> None:
                            while not receipt_started.is_set():
                                await asyncio.sleep(.005)
                        await asyncio.wait_for(wait_for_receipt(), .3)
                        assert not reader.done() and not callback.done()
                        if case == "delayed-receipt":
                            await asyncio.sleep(.55)
                        else:
                            route = replace(active, generation=2)
                            publish(origins.config_root, route)
                    finally:
                        if moved is not None:
                            database, original, replacement = moved
                            database.rename(replacement)
                            original.rename(database)
                        allow_receipt.set()
                    with pytest.raises(PrivateIPCError):
                        await reader
                    with pytest.raises(PrivateIPCError, match="deadline" if case == "delayed-receipt" else "authority"):
                        await receiver
                elif case == "match":
                    assert child is not None
                    output, error = await asyncio.wait_for(child.communicate(), 5)
                    assert child.returncode == 0, error
                    reply = json.loads(output)
                    await receiver
                    requests = owned.current_requests.snapshot(owned)
                    assert reply == {
                        "schema": "bridge.runtime-continuity-observation", "version": 1,
                        "session_id": session_id, "durable_session_id": owned.acp_session_id,
                        "hosting_generation": manager._generation_id, "receipt_id": message,
                        "receipt_stage": "admitted", "callback_incarnation": requests.client_incarnation,
                        "callback_revision": requests.revision, "requests": [item.as_dict() for item in requests.requests],
                        "receiver": active.to_dict(),
                    }
                    assert len(requests.requests) == 1
                    assert "private" not in json.dumps(reply)
                    assert app.state.db.live_message_receipt(session_id, message) == before
                else:
                    with pytest.raises(PrivateIPCError):
                        await asyncio.to_thread(exchange)
                    with pytest.raises(PrivateIPCError):
                        await receiver
                assert not os.path.lexists(address) and not callback.done()
                table = routing.read_table(origins.config_root)
                assert table is not None and table["active"] == route.to_dict()
        finally:
            allow_receipt.set()
            if child is not None and child.returncode is None:
                child.kill()
                await asyncio.wait_for(child.communicate(), 3)
            callback.cancel()
            with suppress(asyncio.CancelledError):
                await callback

    with tempfile.TemporaryDirectory(prefix="bridge-continuity-", dir="/tmp") as name:
        asyncio.run(scenario(Path(name)))
