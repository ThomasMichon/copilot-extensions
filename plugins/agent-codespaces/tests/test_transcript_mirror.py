"""Tests for the Connection Owner's transcript mirror (``transcript_mirror``)."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import subprocess
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_codespaces import connection_owner as owner
from agent_codespaces import session_forwards as sf
from agent_codespaces import transcript_mirror as tm

SID = "0123abcd-4567-89ef-0123-456789abcdef"
SID2 = "fedcba98-7654-3210-fedc-ba9876543210"


def _chunk(sid: str, off: int, data: bytes, *, size: int | None = None, reset: bool = False) -> str:
    size = off + len(data) if size is None else size
    return f"{tm._HEAD}{sid} {off} {size} {1 if reset else 0}\n{base64.b64encode(data).decode()}\n"


def _events(mirror: tm.TranscriptMirror, cs: str | None = None, sid: str = SID) -> bytes:
    return (mirror._root / (cs or "cs-1") / "session-state" / sid / "events.jsonl").read_bytes()


def test_the_script_carries_known_offsets_and_drops_invalid_ids() -> None:
    script = tm.remote_script({SID: 120, "../etc": 5, "x": 1}, limits={SID: 8})
    assert f"{SID}:120:8" in script
    assert "../etc" not in script and " x:1" not in script
    assert tm._DONE in script


def test_the_script_carries_limits_for_new_sessions_too() -> None:
    script = tm.remote_script({}, limits={SID: 128, "../etc": 256}, chunk=64)
    assert f"{SID}:0:128" in script
    assert "../etc" not in script


def test_parse_reads_chunks_and_workspaces_and_skips_garbage() -> None:
    text = (
        _chunk(SID, 0, b'{"a":1}\n')
        + f"{tm._WORKSPACE}{SID}\n{base64.b64encode(b'cwd: /w').decode()}\n"
        + _chunk("../bad-session-id", 0, b"x\n")
        + f"{tm._HEAD}{SID2} 0 5 0\nnot base64!!\n"
        + tm._DONE + "\n"
    )
    chunks, workspaces, complete = tm.parse_output(text)
    assert chunks == [(SID, 0, 8, False, b'{"a":1}\n')]
    assert workspaces == {SID: b"cwd: /w"}
    assert complete


def test_only_whole_lines_are_mirrored_and_the_next_pass_resumes(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path)
    assert mirror.apply("cs-1", _chunk(SID, 0, b'{"a":1}\n{"b":')) == {SID: ["events.jsonl"]}
    assert _events(mirror) == b'{"a":1}\n'
    assert mirror.offsets("cs-1") == {SID: 8}  # the torn line is pulled again
    assert mirror.apply("cs-1", _chunk(SID, 8, b'{"b":2}\n')) == {SID: ["events.jsonl"]}
    assert _events(mirror) == b'{"a":1}\n{"b":2}\n'


def test_a_chunk_without_a_whole_line_or_at_a_stale_offset_changes_nothing(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path)
    mirror.apply("cs-1", _chunk(SID, 0, b'{"a":1}\n'))
    assert mirror.apply("cs-1", _chunk(SID, 8, b'{"partial')) == {}
    assert mirror.apply("cs-1", _chunk(SID, 3, b'{"c":3}\n')) == {}
    assert _events(mirror) == b'{"a":1}\n'


def test_a_new_torn_first_line_does_not_create_a_session_dir_or_workspace(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path, chunk=8)
    text = (
        _chunk(SID, 0, b'{"partial', size=99)
        + f"{tm._WORKSPACE}{SID}\n{base64.b64encode(b'cwd: /w').decode()}\n"
        + tm._DONE + "\n"
    )
    assert mirror.apply("cs-1", text) == {}
    assert not (tmp_path / "cs-1" / "session-state" / SID).exists()
    assert mirror.limits("cs-1") == {SID: 16}


def test_a_replaced_transcript_is_mirrored_again_from_its_start(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path)
    mirror.apply("cs-1", _chunk(SID, 0, b'{"old":1}\n{"old":2}\n'))
    assert mirror.apply("cs-1", _chunk(SID, 0, b'{"new":1}\n', reset=True)) == {SID: ["events.jsonl"]}
    assert _events(mirror) == b'{"new":1}\n'


def _git_bash() -> str | None:
    if sys.platform != "win32":
        return shutil.which("bash")
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramW6432", "")):
        candidate = Path(base) / "Git" / "bin" / "bash.exe"
        if base and candidate.is_file():
            return str(candidate)
    return None


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
def test_the_script_round_trips_a_real_session_state_tree(tmp_path: Path) -> None:
    bash = _git_bash()
    assert bash is not None
    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    (state / SID / "events.jsonl").write_bytes(b'{"n":1}\n{"n":2}\n')
    (state / SID / "workspace.yaml").write_bytes(b"cwd: /workspaces/x\n")
    (state / "not-a-session").mkdir()
    env = {**os.environ, "HOME": str(home)}
    mirror = tm.TranscriptMirror(root=tmp_path / "mirror")

    def run() -> str:
        script = tm.remote_script(mirror.offsets("cs-1"))
        return str(subprocess.run([bash, "-c", script], capture_output=True, text=True,
                                  env=env, check=True).stdout)

    assert mirror.apply("cs-1", run()) == {SID: ["events.jsonl", "workspace.yaml"]}
    assert _events(mirror) == b'{"n":1}\n{"n":2}\n'
    ws = mirror._root / "cs-1" / "session-state" / SID / "workspace.yaml"
    assert ws.read_bytes() == b"cwd: /workspaces/x\n"
    assert tm.parse_output(run())[0] == []  # nothing new: nothing pulled
    with open(state / SID / "events.jsonl", "ab") as fh:
        fh.write(b'{"n":3}\n')
    old = state / SID / "events.jsonl"
    os.utime(old, (1, 1))  # written long ago: a known transcript still catches up
    assert mirror.apply("cs-1", run()) == {SID: ["events.jsonl"]}
    assert _events(mirror) == b'{"n":1}\n{"n":2}\n{"n":3}\n'


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
def test_a_new_first_line_longer_than_the_read_is_mirrored_by_reading_more(tmp_path: Path) -> None:
    bash = _git_bash()
    assert bash is not None
    home = tmp_path / "home"
    (home / ".copilot" / "session-state" / SID).mkdir(parents=True)
    big = b'{"blob":"' + b"x" * 300 + b'"}\n'
    (home / ".copilot" / "session-state" / SID / "events.jsonl").write_bytes(big)
    env = {**os.environ, "HOME": str(home)}
    mirror = tm.TranscriptMirror(root=tmp_path / "mirror", chunk=64)

    def run() -> str:
        script = tm.remote_script(mirror.offsets("cs-1"), limits=mirror.limits("cs-1"), chunk=64)
        return str(subprocess.run([bash, "-c", script], capture_output=True, text=True,
                                  env=env, check=True).stdout)

    assert mirror.apply("cs-1", run()) == {}
    assert not (mirror._root / "cs-1" / "session-state" / SID).exists()
    passes = 1
    while not (mirror._root / "cs-1" / "session-state" / SID / "events.jsonl").is_file() and passes < 10:
        mirror.apply("cs-1", run())
        passes += 1
    assert _events(mirror) == big
    assert mirror.limits("cs-1") == {}  # back to the normal read once it moved


class _Manager:
    def __init__(self, stdout: str, exit_code: int = 0) -> None:
        self.stdout = stdout
        self.exit_code = exit_code
        self.commands: list[str] = []
        self.disconnected = 0

    async def exec(self, codespace: str, command: str, **_kw: Any) -> Any:
        self.commands.append(command)
        return types.SimpleNamespace(exit_code=self.exit_code, stdout=self.stdout, stderr="")

    async def disconnect(self, codespace: str) -> None:
        self.disconnected += 1


def _mirror_with(
    tmp_path: Path, manager: _Manager, pushes: list[tuple[set[str], str]],
) -> tm.TranscriptMirror:
    async def opener(codespace: str) -> _Manager:
        return manager

    def push(source: Path, label: str) -> tuple[bool, str]:
        files = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
        pushes.append((files, label))
        return True, "pushed"

    return tm.TranscriptMirror(open_manager=opener, push=push, root=tmp_path)


@pytest.fixture
def direct_exec(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run(manager: Any, codespace: str, command: str, **kw: Any) -> Any:
        return await manager.exec(codespace, command, **kw)

    monkeypatch.setattr(tm, "exec_with_retry", run)


async def test_a_pass_pushes_its_own_namespace_only_when_something_changed(
    tmp_path: Path, direct_exec: None,
) -> None:
    pushes: list[tuple[set[str], str]] = []
    manager = _Manager(_chunk(SID, 0, b'{"a":1}\n') + _chunk(SID2, 0, b'{"b":1}\n') + tm._DONE + "\n")
    mirror = _mirror_with(tmp_path, manager, pushes)
    result = await mirror("cs-1")
    assert result["ok"] and result["changed"] == 2
    # Its own label: the close-out capture's ``.codespaces/<name>`` is never touched.
    assert pushes[-1][1] == ".codespaces-live/cs-1"
    assert pushes[-1][0] == {f"session-state/{SID}/events.jsonl", f"session-state/{SID2}/events.jsonl"}
    assert manager.disconnected == 1
    # A snapshot of a directory that only grows: nothing it pushed before goes missing.
    manager.stdout = _chunk(SID2, 8, b'{"b":2}\n') + tm._DONE + "\n"
    assert (await mirror("cs-1"))["changed"] == 1
    assert pushes[-1][0] == {f"session-state/{SID}/events.jsonl", f"session-state/{SID2}/events.jsonl"}
    manager.stdout = tm._DONE + "\n"
    assert (await mirror("cs-1"))["changed"] == 0
    assert len(pushes) == 2


async def test_a_pass_with_no_whole_new_line_does_not_push(
    tmp_path: Path, direct_exec: None,
) -> None:
    pushes: list[tuple[set[str], str]] = []
    manager = _Manager(_chunk(SID, 0, b'{"partial', size=99) + tm._DONE + "\n")
    mirror = _mirror_with(tmp_path, manager, pushes)
    assert (await mirror("cs-1"))["changed"] == 0
    assert pushes == []
    assert not (tmp_path / "cs-1.dirty").exists()


async def test_a_failed_read_or_a_bad_name_pushes_nothing(
    tmp_path: Path, direct_exec: None,
) -> None:
    pushes: list[tuple[set[str], str]] = []
    mirror = _mirror_with(tmp_path, _Manager("", exit_code=255), pushes)
    assert not (await mirror("cs-1"))["ok"]
    assert not (await mirror("../x"))["ok"]
    assert pushes == []


async def test_a_failed_push_is_retried_until_it_lands_even_after_a_restart(
    tmp_path: Path, direct_exec: None,
) -> None:
    results = [(False, "hub unreachable"), (False, "still down"), (False, "down"), (True, "pushed")]
    pushes: list[str] = []

    def push(source: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return results[len(pushes) - 1]

    manager = _Manager(_chunk(SID, 0, b'{"a":1}\n') + tm._DONE + "\n")

    async def opener(codespace: str) -> _Manager:
        return manager

    mirror = tm.TranscriptMirror(open_manager=opener, push=push, root=tmp_path)
    assert (await mirror("cs-1"))["ok"] is False
    manager.stdout = tm._DONE + "\n"  # nothing new on the box: the push is still owed
    assert (await mirror("cs-1"))["ok"] is False
    manager.exit_code = 255  # the box can't be read either: the owed push still goes ahead
    assert (await mirror("cs-1"))["ok"] is False
    manager.exit_code = 0
    restarted = tm.TranscriptMirror(open_manager=opener, push=push, root=tmp_path)
    assert (await restarted("cs-1"))["ok"] is True
    assert len(pushes) == 4 and not (tmp_path / "cs-1.dirty").exists()
    assert (await restarted("cs-1")) == {"ok": True, "changed": 0}  # settled: no more pushes
    assert len(pushes) == 4

    async def unreachable(codespace: str) -> _Manager:
        raise OSError("tunnel down")

    settled = tm.TranscriptMirror(open_manager=unreachable, push=push, root=tmp_path)
    assert (await settled("cs-1"))["ok"] is False and len(pushes) == 4  # nothing owed: no push


@pytest.mark.parametrize("output, landed", [
    ("session-sync: ok -> /hub/.codespaces-live/cs-1 (3 files)", True),
    ("session-sync: ok -> /hub/x (3 files)\nsession-sync: excluded 1 detritus file(s) in 1 root(s) (0.1 MiB)", True),
    ("session-sync: disabled via AGENT_LOGGER_SYNC_DISABLED", False),
    ("session-sync: ok -> /hub/x (skipped 1 locked file(s), will retry: a/events.jsonl) (3 files)", False),
    ("", False),
])
def test_only_a_whole_publication_counts_as_landed(output: str, landed: bool) -> None:
    assert tm.landed_whole(output) is landed


async def test_a_zero_exit_push_that_did_not_land_whole_keeps_the_debt(
    tmp_path: Path, direct_exec: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_codespaces.sessions as sessions

    outputs = [
        "session-sync: disabled via AGENT_LOGGER_SYNC_DISABLED",
        "session-sync: ok -> /hub/x (skipped 1 locked file(s), will retry: e) (1 files)",
        "session-sync: ok -> /hub/x (1 files)",
    ]
    calls: list[str] = []

    def fake(source: Path, label: str, *, verbose: bool) -> tuple[bool, str]:
        calls.append(label)
        return True, outputs[len(calls) - 1]  # session-sync exits 0 every time

    monkeypatch.setattr(sessions, "_push_via_session_sync", fake)
    manager = _Manager(_chunk(SID, 0, b'{"a":1}\n') + tm._DONE + "\n")

    async def opener(codespace: str) -> _Manager:
        return manager

    mirror = tm.TranscriptMirror(open_manager=opener, root=tmp_path)
    assert (await mirror("cs-1"))["ok"] is False  # disabled: nothing was pushed
    assert (tmp_path / "cs-1.dirty").exists()
    manager.stdout = tm._DONE + "\n"
    assert (await mirror("cs-1"))["ok"] is False  # partial: a locked file was skipped
    assert (tmp_path / "cs-1.dirty").exists()
    assert (await mirror("cs-1"))["ok"] is True
    assert not (tmp_path / "cs-1.dirty").exists() and len(calls) == 3


async def test_a_pass_skips_a_codespace_another_owner_is_mirroring(
    tmp_path: Path, direct_exec: None,
) -> None:
    from single_instance_lease import SingleInstance

    pushes: list[tuple[set[str], str]] = []
    mirror = _mirror_with(tmp_path, _Manager(_chunk(SID, 0, b'{"a":1}\n') + tm._DONE + "\n"), pushes)
    other = SingleInstance(tmp_path, service="transcript-mirror", lock_name="cs-1.lock")
    other.acquire()
    try:
        out = await mirror("cs-1")
        assert out["changed"] == 0 and "another pass" in out["detail"] and pushes == []
    finally:
        other.release()
    assert (await mirror("cs-1"))["changed"] == 1


def test_prune_if_clean_removes_only_settled_mirrors(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path)
    (tmp_path / "cs-1" / "session-state" / SID).mkdir(parents=True)
    (tmp_path / "cs-1" / "session-state" / SID / "events.jsonl").write_text(
        "{}\n", encoding="utf-8",
    )
    assert mirror.prune_if_clean("cs-1")
    assert not (tmp_path / "cs-1").exists()
    assert (tmp_path / "cs-1.lock").exists()  # kept: removing it would split the lock

    (tmp_path / "cs-1" / "session-state" / SID).mkdir(parents=True)
    (tmp_path / "cs-1.dirty").touch()
    assert not mirror.prune_if_clean("cs-1")
    assert (tmp_path / "cs-1").exists()


async def test_a_prune_requested_while_a_push_is_owed_happens_once_it_lands(tmp_path: Path) -> None:
    from single_instance_lease import SingleInstance

    results = [(False, "hub down"), (True, "pushed")]
    pushes: list[str] = []

    def push(source: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return results[len(pushes) - 1]

    mirror = tm.TranscriptMirror(push=push, root=tmp_path)
    (tmp_path / "cs-1" / "session-state" / SID).mkdir(parents=True)
    (tmp_path / "cs-1.dirty").touch()
    assert not mirror.request_prune("cs-1")  # deleted with a push still owed: kept, and remembered
    assert (tmp_path / "cs-1.prune").exists() and mirror.owed_codespaces() == ["cs-1"]
    restarted = tm.TranscriptMirror(push=push, root=tmp_path)
    await restarted.push_owed("cs-1")  # the push fails: still owed, still there
    assert (tmp_path / "cs-1").exists() and (tmp_path / "cs-1.prune").exists()
    await restarted.push_owed("cs-1")  # it lands: the requested prune follows
    assert not (tmp_path / "cs-1").exists() and not (tmp_path / "cs-1.prune").exists()
    assert restarted.owed_codespaces() == [] and len(pushes) == 2

    # Deleted mid-pass (its lock held, nothing owed): the next owed pass prunes it.
    (tmp_path / "cs-2" / "session-state" / SID).mkdir(parents=True)
    held = SingleInstance(tmp_path, service="transcript-mirror", lock_name="cs-2.lock")
    held.acquire()
    try:
        assert not mirror.request_prune("cs-2")
    finally:
        held.release()
    assert mirror.owed_codespaces() == ["cs-2"]
    assert (await mirror.push_owed("cs-2")) == {"ok": True, "changed": 0}
    assert not (tmp_path / "cs-2").exists() and mirror.owed_codespaces() == []

    # Deleted during a first pass: it holds the lock, its directory isn't made yet.
    first = SingleInstance(tmp_path, service="transcript-mirror", lock_name="cs-3.lock")
    first.acquire()
    try:
        assert not mirror.request_prune("cs-3")
        (tmp_path / "cs-3" / "session-state" / SID).mkdir(parents=True)  # the pass then writes
    finally:
        first.release()
    assert mirror.owed_codespaces() == ["cs-3"]
    await mirror.push_owed("cs-3")
    assert not (tmp_path / "cs-3").exists() and mirror.owed_codespaces() == []
    assert not mirror.request_prune("cs-4")  # never mirrored: nothing to remember
    assert not (tmp_path / "cs-4.prune").exists()


async def test_a_push_debt_with_no_mirror_left_is_dropped_not_retried_forever(
    tmp_path: Path,
) -> None:
    pushes: list[str] = []

    def fail_push(source: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return False, "no source"

    mirror = tm.TranscriptMirror(push=fail_push, root=tmp_path)
    (tmp_path / "cs-1.dirty").touch()  # its directory never made it (or was removed by hand)
    assert (await mirror.push_owed("cs-1")) == {"ok": True, "changed": 0}
    assert pushes == [] and mirror.owed_codespaces() == []


async def test_a_cancelled_pass_keeps_the_codespace_until_its_push_finishes(
    tmp_path: Path, direct_exec: None,
) -> None:
    import threading

    from single_instance_lease import AlreadyRunningError, SingleInstance

    entered, go = threading.Event(), threading.Event()

    def slow_push(source: Path, label: str) -> tuple[bool, str]:
        entered.set()
        go.wait(10)
        return True, "pushed"

    async def opener(codespace: str) -> _Manager:
        return _Manager(_chunk(SID, 0, b'{"a":1}\n') + tm._DONE + "\n")

    mirror = tm.TranscriptMirror(open_manager=opener, push=slow_push, root=tmp_path)
    task = asyncio.ensure_future(mirror("cs-1"))
    await asyncio.to_thread(entered.wait, 10)
    task.cancel()  # the Owner shutting down
    await asyncio.sleep(0)
    assert not task.done()
    probe = SingleInstance(tmp_path, service="transcript-mirror", lock_name="cs-1.lock")
    with pytest.raises(AlreadyRunningError):  # the push thread still runs, so the lock holds
        probe.acquire()
    go.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    for _ in range(100):
        try:
            probe.acquire()
            break
        except AlreadyRunningError:
            await asyncio.sleep(0.05)
    assert probe.held
    probe.release()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(owner, "OWNER_FILE", tmp_path / "connection-owner.json")
    monkeypatch.setattr(owner, "_LOCK_FILE", tmp_path / "connection-owner.lock")
    monkeypatch.setattr(owner, "LIVE_FILE", tmp_path / "connection-owner.live.json")
    monkeypatch.setattr(owner, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(owner, "ensure_runtime_dir", lambda: None)
    return tmp_path


class _Channel:
    is_alive = True

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass


async def _probe_once(verdict: bool | None, mirrored: list[str]) -> None:
    async def session_probe(codespace: str, muxes: list[Any]) -> dict[Any, bool | None]:
        return {m: verdict for m in muxes}

    async def mirror(codespace: str) -> None:
        mirrored.append(codespace)

    forwards = sf.SessionForwards(
        lambda cs, port: _Channel(), session_probe, transcript_mirror=mirror,
    )
    owner.hold("cs-1", "cli:a", daemon_port=41234, mux_session="wt-a", confirmed=True)
    await forwards.probe(owner.list_holds())
    for task in list(forwards._mirroring.values()):
        await task
    await forwards.shutdown()


async def test_the_owner_mirrors_only_while_a_session_provably_runs(store: Path) -> None:
    mirrored: list[str] = []
    await _probe_once(True, mirrored)
    assert mirrored == ["cs-1"]
    for verdict in (False, None):  # stopped or unknown: never connect (it would wake the box)
        mirrored.clear()
        owner.release("cs-1", "cli:a")
        await _probe_once(verdict, mirrored)
        assert mirrored == []


async def test_a_failing_mirror_never_breaks_the_probe(store: Path) -> None:
    async def session_probe(codespace: str, muxes: list[Any]) -> dict[Any, bool | None]:
        return {m: True for m in muxes}

    async def mirror(codespace: str) -> None:
        raise RuntimeError("boom")

    forwards = sf.SessionForwards(
        lambda cs, port: _Channel(), session_probe, transcript_mirror=mirror,
    )
    owner.hold("cs-1", "cli:a", daemon_port=41234, mux_session="wt-a", confirmed=True)
    await forwards.probe(owner.list_holds())
    await forwards._mirroring["cs-1"]
    assert owner.list_holds()[0].sessions  # tenant still renewed
    await forwards.shutdown()


def test_the_owner_can_turn_the_mirror_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_codespaces import owner_cli

    monkeypatch.setenv("AGENT_CODESPACES_TRANSCRIPT_MIRROR", "0")
    assert owner_cli._transcript_mirror() is None  # type: ignore[no-untyped-call]
    monkeypatch.delenv("AGENT_CODESPACES_TRANSCRIPT_MIRROR")
    assert isinstance(owner_cli._transcript_mirror(), tm.TranscriptMirror)  # type: ignore[no-untyped-call]


# ── S4b real-Bash integration & 10,000-history work-budget regression ────────


def _to_posix_path(path: Path) -> str:
    """Convert a local filesystem path to POSIX format for GNU/Git Bash."""
    if sys.platform != "win32":
        return str(path)
    resolved = str(path.resolve())
    if len(resolved) >= 2 and resolved[1] == ":":
        drive = resolved[0].lower()
        rest = resolved[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return resolved.replace("\\", "/")


def _make_counting_shims(shim_dir: Path, log_file: Path) -> dict[str, str]:
    """Create thin PATH shims around GNU utilities to count actual invocations and arg counts."""
    bash = _git_bash()
    assert bash is not None
    shim_dir.mkdir(parents=True, exist_ok=True)
    utils = ("stat", "find", "awk", "tr", "tail", "head", "base64")
    # Resolve the real binary paths inside the exact bash environment.
    probe = subprocess.run(
        [bash, "-c", " ".join(f'printf "%s=%s\\n" {u} "$(command -v {u})";' for u in utils)],
        capture_output=True, text=True, check=True,
    )
    resolved: dict[str, str] = {}
    for line in probe.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if v.strip():
                resolved[k.strip()] = v.strip()

    log_posix = _to_posix_path(log_file)
    for util, real_bin in resolved.items():
        shim = shim_dir / util
        body = (
            "#!/bin/sh\n"
            f'printf "%s %d\\n" "{util}" "$#" >> "{log_posix}"\n'
            f'exec "{real_bin}" "$@"\n'
        )
        shim.write_bytes(body.encode("utf-8"))
        shim.chmod(0o755)
    return resolved


def _read_shim_counts(log_file: Path) -> tuple[dict[str, int], int]:
    """Return ``(invocations_by_util, total_stat_path_args)``."""
    counts: dict[str, int] = {}
    stat_paths = 0
    if not log_file.is_file():
        return counts, 0
    for line in log_file.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        util, argc = parts[0], int(parts[1])
        counts[util] = counts.get(util, 0) + 1
        if util == "stat":
            # ``stat -c <fmt> -- <path1> ...`` has 3 leading option args.
            stat_paths += max(0, argc - 3)
    return counts, stat_paths


class _BashManager:
    """Real GNU Bash execution manager for end-to-end S4b mirror testing."""

    def __init__(
        self,
        home: Path,
        *,
        shim_dir: Path | None = None,
        count_log: Path | None = None,
        truncate_done: bool = False,
    ) -> None:
        self.home = home
        self.shim_dir = shim_dir
        self.count_log = count_log
        self.truncate_done = truncate_done
        self.last_stdout = ""
        self.last_payload_bytes = 0
        self.exec_calls = 0

    async def exec(self, codespace: str, command: str, **_kw: Any) -> Any:
        import shlex

        self.exec_calls += 1
        bash = _git_bash()
        assert bash is not None
        tokens = shlex.split(command)
        # Unwrap ``bash -lc <script>`` produced by wrap_login_shell.
        inner = tokens[-1] if len(tokens) >= 3 and tokens[0] == "bash" and tokens[1] == "-lc" else command
        if self.shim_dir is not None:
            shim_posix = _to_posix_path(self.shim_dir)
            inner = f'export PATH="{shim_posix}:$PATH"\n{inner}'
        if self.count_log is not None and self.count_log.exists():
            self.count_log.unlink()
        env = {**os.environ, "HOME": str(self.home)}
        proc = subprocess.run(
            [bash, "-s"],
            input=inner,
            capture_output=True, text=True, env=env, check=False,
        )
        stdout = proc.stdout
        if self.truncate_done:
            stdout = stdout.replace(tm._DONE, "")
        self.last_stdout = stdout
        parsed = tm.parse_indexed_output(stdout)
        self.last_payload_bytes = sum(len(c[4]) for c in parsed.chunks)
        return types.SimpleNamespace(exit_code=proc.returncode, stdout=stdout, stderr=proc.stderr)

    async def disconnect(self, codespace: str) -> None:
        return None


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_s4b_real_bash_lifecycle_truncation_replacement_and_partial_lines(
    tmp_path: Path, direct_exec: None,
) -> None:
    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    ev = state / SID / "events.jsonl"
    ws = state / SID / "workspace.yaml"
    ev.write_bytes(b'{"n":1}\n{"n":2}\n')
    ws.write_bytes(b"cwd: /workspaces/demo\n")

    now = [10_000.0]
    pushes: list[tuple[set[str], str]] = []
    mgr = _BashManager(home)

    async def opener(_cs: str) -> _BashManager:
        return mgr

    def push(source: Path, label: str) -> tuple[bool, str]:
        files = {p.relative_to(source).as_posix() for p in source.rglob("*") if p.is_file()}
        pushes.append((files, label))
        return True, "pushed"

    mirror = tm.TranscriptMirror(
        open_manager=opener,
        push=push,
        root=tmp_path / "mirror",
        chunk=64,
        max_pending_bytes=512,
        discovery_interval_seconds=600.0,
        quiet_verify_interval_seconds=600.0,
        retire_after_idle_polls=3,
        clock=lambda: now[0],
    )

    # 1. Cold start discovers active session and pushes ONLY mirror files (no .index/).
    res1 = await mirror("cs-1")
    assert res1["ok"] and res1["changed"] == 1
    assert _events(mirror) == b'{"n":1}\n{"n":2}\n'
    assert pushes[-1][1] == ".codespaces-live/cs-1"
    assert pushes[-1][0] == {
        f"session-state/{SID}/events.jsonl",
        f"session-state/{SID}/workspace.yaml",
    }
    assert (tmp_path / "mirror" / ".index" / "cs-1" / "catalog.json").is_file()

    # 2. Second unchanged pass transfers ZERO transcript payload bytes and starts ZERO pushes.
    now[0] += 10.0
    res2 = await mirror("cs-1")
    assert res2 == {"ok": True, "changed": 0}
    assert mgr.last_payload_bytes == 0
    assert len(pushes) == 1

    # 3. Truncation to ZERO bytes yields explicit reset and truncates local mirror.
    ev.write_bytes(b"")
    now[0] += 10.0
    res3 = await mirror("cs-1")
    assert res3["ok"] and res3["changed"] == 1
    assert _events(mirror) == b""
    assert len(pushes) == 2

    # Unchanged pass after zero truncation transfers zero bytes and no push.
    now[0] += 10.0
    assert await mirror("cs-1") == {"ok": True, "changed": 0}
    assert mgr.last_payload_bytes == 0
    assert len(pushes) == 2

    # 4. Append fresh content, then same-size replacement via atomic rename (new inode).
    ev.write_bytes(b'{"v":"aaaa"}\n')
    now[0] += 10.0
    assert (await mirror("cs-1"))["changed"] == 1
    assert _events(mirror) == b'{"v":"aaaa"}\n'

    repl = state / SID / "events.jsonl.new"
    repl.write_bytes(b'{"v":"bbbb"}\n')  # exact same byte length (13), different inode
    os.replace(repl, ev)
    now[0] += 10.0
    assert (await mirror("cs-1"))["changed"] == 1
    assert _events(mirror) == b'{"v":"bbbb"}\n'  # replaced, never appended

    # 5. Same-size replacement with SAME inode (in-place overwrite + bumped mtime).
    with open(ev, "r+b") as rw_fh:
        rw_fh.seek(0)
        rw_fh.write(b'{"v":"cccc"}\n')
    st_cur = ev.stat()
    os.utime(ev, ns=(st_cur.st_atime_ns + 5_000_000_000, st_cur.st_mtime_ns + 5_000_000_000))
    now[0] += 10.0
    assert (await mirror("cs-1"))["changed"] == 1
    assert _events(mirror) == b'{"v":"cccc"}\n'

    # 6. Copy-truncate + regrow to LARGER size on SAME inode: continuity check forces reset.
    with open(ev, "r+b") as rw_fh2:
        rw_fh2.seek(0)
        rw_fh2.truncate(0)
        rw_fh2.write(b'{"v":"dddd"}\n{"v":"eeee"}\n')
    st_cur = ev.stat()
    os.utime(ev, ns=(st_cur.st_atime_ns + 5_000_000_000, st_cur.st_mtime_ns + 5_000_000_000))
    now[0] += 10.0
    assert (await mirror("cs-1"))["changed"] == 1
    assert _events(mirror) == b'{"v":"dddd"}\n{"v":"eeee"}\n'  # never mixed old+new

    # 7. Huge partial line across many chunks: resumed without re-downloading prior bytes.
    big_line = b'{"blob":"' + b"z" * 240 + b'"}\n'
    with open(ev, "ab") as ab_fh:
        ab_fh.write(big_line)
    total_downloaded = 0
    passes = 0
    while _events(mirror) == b'{"v":"dddd"}\n{"v":"eeee"}\n' and passes < 10:
        now[0] += 10.0
        await mirror("cs-1")
        total_downloaded += mgr.last_payload_bytes
        passes += 1
        assert not any(
            p.suffix == ".part" for p in (tmp_path / "mirror" / "cs-1").rglob("*")
        )
    assert _events(mirror) == b'{"v":"dddd"}\n{"v":"eeee"}\n' + big_line
    assert total_downloaded == len(big_line)  # zero bytes re-downloaded!
    assert not mirror.index_store.pending_path("cs-1", SID).exists()

    # 8. Missing completion marker refuses to advance cursor or clear debt.
    with open(ev, "ab") as ab_fh2:
        ab_fh2.write(b'{"after_drop":1}\n')
    mgr.truncate_done = True
    now[0] += 10.0
    dropped = await mirror("cs-1")
    assert dropped["ok"] is False and "incomplete" in dropped["detail"]
    assert _events(mirror) == b'{"v":"dddd"}\n{"v":"eeee"}\n' + big_line

    # Next clean pass recovers exact bytes from last confirmed offset.
    mgr.truncate_done = False
    now[0] += 10.0
    recovered = await mirror("cs-1")
    assert recovered["ok"] and recovered["changed"] == 1
    assert _events(mirror) == b'{"v":"dddd"}\n{"v":"eeee"}\n' + big_line + b'{"after_drop":1}\n'


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_10000_history_fixture_has_bounded_steady_state_work_and_guard_catches_regression(
    tmp_path: Path, direct_exec: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#7950 acceptance: 10,000 historical dirs + 10,000 catalog entries + 1 active transcript."""
    from agent_codespaces import transcript_index as ti

    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    state.mkdir(parents=True)

    # Create 10,000 historical remote directories + 1 active changing transcript.
    hist_count = 10_000
    hist_sids = [f"00000000-0000-0000-0000-{i:012x}" for i in range(hist_count)]
    state_str = str(state)
    for hsid in hist_sids:
        os.mkdir(os.path.join(state_str, hsid))

    active_sid = "ffffffff-ffff-ffff-ffff-ffffffffffff"
    active_dir = state / active_sid
    active_dir.mkdir()
    active_ev = active_dir / "events.jsonl"
    active_ev.write_bytes(b'{"active":1}\n')

    # Prepare local mirror & durable catalog representing post-initial-discovery steady state
    # with 10,000 known historical entries + 1 active entry.
    mirror_root = tmp_path / "mirror"
    local_active = mirror_root / "cs-1" / "session-state" / active_sid / "events.jsonl"
    local_active.parent.mkdir(parents=True)
    local_active.write_bytes(b'{"active":1}\n')
    lst = local_active.stat()
    anc_off, anc_b64, head_b64 = ti.compute_file_anchors(local_active)

    # Capture real remote root_sig and active file stat via bash so steady-state starts exact.
    bash = _git_bash()
    assert bash is not None
    sig_out = subprocess.run(
        [
            bash,
            "-c",
            (
                "cd ~/.copilot/session-state && "
                f"stat -c '%d|%i|%s|%y|%z|%n' -- . {active_sid}/events.jsonl"
            ),
        ],
        capture_output=True, text=True, env={**os.environ, "HOME": str(home)}, check=True,
    ).stdout.splitlines()
    root_parts = sig_out[0].split("|")
    root_sig = f"{root_parts[0]}|{root_parts[1]}|{root_parts[3]}|{root_parts[4]}"
    act_parts = sig_out[1].split("|")
    act_inc = ti.FileIncarnation(
        dev=int(act_parts[0]),
        ino=int(act_parts[1]),
        size=int(act_parts[2]),
        mtime=act_parts[3],
        ctime=act_parts[4],
    )

    now = [20_000.0]
    entries: dict[str, ti.MirrorCursor] = {
        hsid: ti.MirrorCursor(
            sid=hsid,
            remote=ti.FileIncarnation(dev=1, ino=idx + 1, size=0, mtime="old", ctime="old"),
            mirrored=False,
            state="quiet",
        )
        for idx, hsid in enumerate(hist_sids)
    }
    entries[active_sid] = ti.MirrorCursor(
        sid=active_sid,
        remote=act_inc,
        committed_offset=len(b'{"active":1}\n'),
        read_offset=len(b'{"active":1}\n'),
        continuity_anchor_offset=anc_off,
        continuity_anchor_b64=anc_b64,
        head_anchor_b64=head_b64,
        local_size=lst.st_size,
        local_ino=lst.st_ino,
        local_mtime_ns=lst.st_mtime_ns,
        mirrored=True,
        workspace_mirrored=True,
        state="active",
    )
    store_idx = ti.TranscriptIndexStore(mirror_root)
    cat = ti.VenueCatalog(
        codespace="cs-1",
        source_key=store_idx.source_key("cs-1"),
        root_sig=root_sig,
        last_discovery_at=now[0],
        last_quiet_verify_at=now[0],
        initialized=True,
        entries=entries,
    )
    assert store_idx.save_fenced(cat, expected_generation=0) is True

    shim_dir = tmp_path / "shims"
    count_log = tmp_path / "counts.log"
    _make_counting_shims(shim_dir, count_log)

    pushes: list[str] = []
    mgr = _BashManager(home, shim_dir=shim_dir, count_log=count_log)

    async def opener(_cs: str) -> _BashManager:
        return mgr

    def ok_push(_src: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return True, "pushed"

    mirror = tm.TranscriptMirror(
        open_manager=opener,
        push=ok_push,
        root=mirror_root,
        discovery_interval_seconds=120.0,
        discovery_page_size=50,
        quiet_verify_interval_seconds=120.0,
        quiet_verify_batch_size=25,
        clock=lambda: now[0],
    )

    # Spy on local session-state enumeration: must be ZERO on steady-state polls.
    local_enum_calls: list[Path] = []
    real_iterdir = Path.iterdir
    local_state_dir = mirror_root / "cs-1" / "session-state"

    def spy_iterdir(self: Path) -> Iterator[Path]:
        if self == local_state_dir:
            local_enum_calls.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", spy_iterdir)

    # Pass A: Ordinary no-discovery-due poll with 1 changing active transcript.
    with open(active_ev, "ab") as fh:
        fh.write(b'{"active":2}\n')
    now[0] += 10.0
    res_a = await mirror("cs-1")
    assert res_a["ok"] and res_a["changed"] == 1
    assert local_active.read_bytes() == b'{"active":1}\n{"active":2}\n'
    counts_a, stat_paths_a = _read_shim_counts(count_log)
    assert counts_a.get("find", 0) == 0
    assert counts_a.get("awk", 0) == 0
    assert counts_a.get("tr", 0) == 0
    assert counts_a.get("stat", 0) == 1
    assert stat_paths_a <= 3  # only '.' and active_sid/events.jsonl
    assert local_enum_calls == []

    # Pass B: Second unchanged pass -> ZERO transcript payload bytes, ZERO pushes,
    # ZERO tail/head/base64/find/awk/tr, ONE stat of <= 3 paths, ZERO catalog disk writes.
    cat_file = store_idx.catalog_path("cs-1")
    cat_mtime_before = cat_file.stat().st_mtime_ns
    cat_gen_before = store_idx.current_generation("cs-1")
    now[0] += 10.0
    res_b = await mirror("cs-1")
    assert res_b == {"ok": True, "changed": 0}
    assert mgr.last_payload_bytes == 0
    assert len(pushes) == 1
    counts_b, stat_paths_b = _read_shim_counts(count_log)
    assert counts_b == {"stat": 1}
    assert stat_paths_b <= 3
    assert local_enum_calls == []
    assert cat_file.stat().st_mtime_ns == cat_mtime_before
    assert store_idx.current_generation("cs-1") == cat_gen_before

    # Pass C: Due compatibility discovery page (B=50) + rotating quiet verify batch (Q=25).
    now[0] += 130.0
    res_c = await mirror("cs-1")
    assert res_c == {"ok": True, "changed": 0}
    counts_c, stat_paths_c = _read_shim_counts(count_log)
    assert counts_c.get("find", 0) == 0
    assert counts_c.get("awk", 0) == 0
    assert counts_c.get("tr", 0) == 0
    assert stat_paths_c <= 1 + 1 + 25 + 50  # O(B + Q + active), strictly bounded
    cat_after, _ = store_idx.load_or_rebuild("cs-1")
    assert cat_after.discovery_after_sid != ""
    assert cat_after.quiet_cursor_sid != ""
    assert local_enum_calls == []

    # Negative guard proof: an injected full-history per-dir lookup violates the work budget.
    if count_log.exists():
        count_log.unlink()
    shim_posix = _to_posix_path(shim_dir)
    injected_regression = (
        f'export PATH="{shim_posix}:$PATH"\n'
        'cd ~/.copilot/session-state\n'
        'known="00000000-0000-0000-0000-000000000000:0:1024"\n'
        'for d in 00000000-0000-0000-0000-00000000000*/; do '
        'sid=${d%/}; printf "%s" "$known" | tr " " "\\n" | awk -F: -v s="$sid" \'$1==s {print $2}\' >/dev/null; '
        'done\n'
    )
    subprocess.run(
        [bash, "-c", injected_regression],
        capture_output=True, text=True, env={**os.environ, "HOME": str(home)}, check=True,
    )
    reg_counts, _ = _read_shim_counts(count_log)
    with pytest.raises(AssertionError):
        assert reg_counts.get("awk", 0) == 0 and reg_counts.get("tr", 0) == 0

