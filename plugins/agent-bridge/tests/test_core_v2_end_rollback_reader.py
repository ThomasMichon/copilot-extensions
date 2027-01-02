"""Verify durable exact-end custody across the prior Bridge reader."""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import tarfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from agent_bridge_contract_git import clean_git_environment, require_local_object_reads
from test_core_v2_end_retirement import reopen_facade as _reopen_facade
from test_core_v2_routes import _FakeTransport

from agent_bridge.core_v2.transports import HostRegistration, TransportUnavailableError

reopen_facade = _reopen_facade
_PRIOR = "b8d08f83cd95edd017b64423c59b4ac6c6bec020"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="requires the Linux exact-stop owner identity")
async def test_prior_runtime_cannot_resume_or_reassign_then_current_reconciles(
    reopen_facade: Any, tmp_path: Path,
) -> None:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is required to read the prior source fixture")
    env = clean_git_environment()
    try:
        require_local_object_reads()
        location = subprocess.run(  # noqa: S603 - fixed Git arguments
            [git, "rev-parse", "--show-toplevel"], cwd=Path(__file__).parent,
            capture_output=True, text=True, env=env, timeout=5,
        )
        if location.returncode != 0:
            pytest.skip("the prior source fixture requires the repository checkout")
        archive = subprocess.run(  # noqa: S603 - fixed revision and source subtree
            [git, "archive", _PRIOR, "plugins/agent-bridge/src"], cwd=location.stdout.strip(),
            capture_output=True, env=env, timeout=15,
        )
    except (RuntimeError, OSError, subprocess.SubprocessError):
        pytest.skip("bounded local-only source extraction is unavailable")
    if archive.returncode != 0:
        pytest.skip("prior Bridge source is not present in this checkout")
    prior = tmp_path / "prior"
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as files:
        for info in files:
            if not info.isfile():
                continue
            member = PurePosixPath(info.name)
            assert member.parts[:3] == ("plugins", "agent-bridge", "src")
            assert ".." not in member.parts
            dest = prior.joinpath(*member.parts)
            dest.parent.mkdir(parents=True, exist_ok=True)
            content = files.extractfile(info)
            assert content is not None
            with content:
                dest.write_bytes(content.read())

    class LostReply(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[..., Awaitable[Any]],
        ) -> bool:
            await before_dispatch()
            await self.stop_host(reg)
            return False

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original.session_id == sid and sid not in self.registrations

    transport = LostReply()
    current, db = reopen_facade(transport)
    sid, key = "held-prior-bridge", "original"
    try:
        await current.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("held-worktree", sid, now=time.time())
        with pytest.raises(TransportUnavailableError, match="stop was not confirmed"):
            await current.end_session(sid, force=True, dedup_key=key)
        assert db.exact_end_worktree_held(sid)
    finally:
        await current.shutdown_core_v2()
        db.close()

    checker = """
import asyncio
import sqlite3
import sys
import time
from pathlib import Path

from agent_bridge.core_v2.transport_builder import build_venue_transport
from agent_bridge.core_v2.wiring import create_core_v2_facade
from agent_bridge.db import Database
from agent_bridge.session_manager import SessionManager

async def check():
    db = Database(Path(sys.argv[1]))
    sid = sys.argv[3]
    assert not hasattr(db, "exact_end_worktree_held")
    facade = create_core_v2_facade(
        legacy_manager=SessionManager(db, defer_rehydrate=True),
        db_path=Path(sys.argv[2]),
        enabled=True,
        transport_factory=build_venue_transport,
    )

    async def allow_fixture(*args, **kwargs):
        pass

    facade._check_hosting_policy = allow_fixture
    try:
        try:
            await facade.resume_session(sid, drain=False)
        except ValueError as exc:
            assert "Unsupported core_v2 target shape" in str(exc)
        else:
            raise AssertionError("prior runtime resumed a held session")
        try:
            db.reserve_worktree_ownership(
                "held-worktree", "replacement", now=time.time(), reclaim=True,
            )
        except sqlite3.IntegrityError as exc:
            assert "exact end retains placement" in str(exc)
        else:
            raise AssertionError("prior runtime reassigned held placement")
        assert db.get_worktree_ownership("held-worktree")["session_id"] == sid
    finally:
        await facade.shutdown_core_v2()
        db.close()

asyncio.run(check())
"""
    verified = subprocess.run(  # noqa: S603 - in-test checker with a pinned prior module path
        [
            sys.executable, "-c", checker, str(tmp_path / "bridge.db"),
            str(tmp_path / "registry.db"), sid,
        ],
        env={**os.environ, "PYTHONPATH": str(prior / "plugins/agent-bridge/src")},
        cwd=tmp_path, capture_output=True, timeout=15, text=True,
    )
    assert verified.returncode == 0, verified.stderr

    current, db = reopen_facade(transport)
    try:
        ended = await current.end_session(sid, force=True, dedup_key=key)
        assert ended.status.value == "ended" and transport.stop_calls == 1
        assert db.get_worktree_ownership("held-worktree") is None
    finally:
        await current.shutdown_core_v2()
        db.close()
