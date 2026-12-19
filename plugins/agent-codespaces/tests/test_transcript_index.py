"""Unit tests for the durable transcript catalog and cursor store (``transcript_index``)."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from pathlib import Path

import pytest

from agent_codespaces import transcript_index as ti
from agent_codespaces import transcript_mirror as tm

SID = "0123abcd-4567-89ef-0123-456789abcdef"
SID2 = "fedcba98-7654-3210-fedc-ba9876543210"
SID3 = "11111111-2222-3333-4444-555555555555"


def test_published_catch_up_latency_bounds() -> None:
    # Default 10,000 catalog, B=250, 120s => 40 pages * 120s = 4800s.
    assert ti.max_discovery_cycle_seconds() == 4800.0
    # Default 10,000 catalog, Q=30, 120s => 334 batches * 120s = 40080s.
    assert ti.max_quiet_verify_cycle_seconds() == 40080.0
    assert ti.max_discovery_cycle_seconds(1000, page_size=250, interval_seconds=60.0) == 240.0
    assert ti.max_quiet_verify_cycle_seconds(0) == 0.0


def test_index_and_pending_paths_stay_outside_pushed_mirror_dir(tmp_path: Path) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    pushed_root = tmp_path / "cs-1"
    cat = store.catalog_path("cs-1")
    pend = store.pending_path("cs-1", SID)
    assert not cat.is_relative_to(pushed_root)
    assert not pend.is_relative_to(pushed_root)
    assert cat.is_relative_to(tmp_path / ti.INDEX_DIR_NAME / "cs-1")
    assert pend.is_relative_to(tmp_path / ti.INDEX_DIR_NAME / "cs-1" / ti.PENDING_DIR_NAME)


def test_save_fenced_persists_atomically_and_rejects_stale_generation(tmp_path: Path) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    cat, rebuilt = store.load_or_rebuild("cs-1")
    assert rebuilt is True
    assert cat.catalog_generation == 0
    assert store.save_fenced(cat, expected_generation=0) is True
    assert cat.catalog_generation == 1

    loaded, rebuilt2 = store.load_or_rebuild("cs-1")
    assert rebuilt2 is False
    assert loaded.catalog_generation == 1

    # Another writer advances generation to 2.
    assert store.save_fenced(loaded, expected_generation=1) is True
    assert loaded.catalog_generation == 2

    # Stale writer holding expected_generation=1 is fenced off.
    stale = ti.VenueCatalog(codespace="cs-1", source_key=store.source_key("cs-1"))
    assert store.save_fenced(stale, expected_generation=1) is False
    assert store.current_generation("cs-1") == 2


def test_corrupt_or_wrong_schema_catalog_rebuilds_without_deleting_mirror_or_debt(
    tmp_path: Path,
) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    events = tmp_path / "cs-1" / "session-state" / SID / "events.jsonl"
    events.parent.mkdir(parents=True)
    payload = b'{"line":1}\n{"line":2}\n'
    events.write_bytes(payload)
    (events.parent / "workspace.yaml").write_bytes(b"cwd: /workspaces/repo\n")
    dirty = tmp_path / "cs-1.dirty"
    dirty.touch()
    # Orphan pending file should be dropped on corrupt rebuild.
    store.write_pending("cs-1", SID, b"stale-partial")

    # Corrupt JSON catalog.
    cat_path = store.catalog_path("cs-1")
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text("{not valid json", encoding="utf-8")

    cat, rebuilt = store.load_or_rebuild("cs-1")
    assert rebuilt is True
    assert events.read_bytes() == payload
    assert dirty.exists()
    assert not store.pending_path("cs-1", SID).exists()
    assert SID in cat.entries
    cur = cat.entries[SID]
    assert cur.committed_offset == len(payload)
    assert cur.read_offset == len(payload)
    assert cur.mirrored is True
    assert cur.workspace_mirrored is True
    assert base64.b64decode(cur.continuity_anchor_b64) == payload[-ti.CONTINUITY_ANCHOR_BYTES:]
    assert base64.b64decode(cur.head_anchor_b64) == payload[:ti.HEAD_ANCHOR_BYTES]

    # Unsupported schema version also triggers rebuild without destroying mirror/debt.
    cat_path.write_text('{"schema_version": 999, "codespace": "cs-1"}', encoding="utf-8")
    cat2, rebuilt2 = store.load_or_rebuild("cs-1")
    assert rebuilt2 is True
    assert events.read_bytes() == payload
    assert dirty.exists()
    assert SID in cat2.entries


def test_crash_after_append_before_cursor_commit_reconciles_local_file_in_o1(
    tmp_path: Path,
) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    events = tmp_path / "cs-1" / "session-state" / SID / "events.jsonl"
    events.parent.mkdir(parents=True)
    line1 = b'{"n":1}\n'
    events.write_bytes(line1)
    st1 = events.stat()
    anc_off, anc_b64, head_b64 = ti.compute_file_anchors(events)

    cat = ti.VenueCatalog(
        codespace="cs-1",
        source_key=store.source_key("cs-1"),
        initialized=True,
        last_discovery_at=1000.0,
        last_quiet_verify_at=1000.0,
        entries={
            SID: ti.MirrorCursor(
                sid=SID,
                remote=ti.FileIncarnation(dev=1, ino=2, size=len(line1), mtime="t1", ctime="t1"),
                committed_offset=len(line1),
                read_offset=len(line1),
                continuity_anchor_offset=anc_off,
                continuity_anchor_b64=anc_b64,
                head_anchor_b64=head_b64,
                local_size=len(line1),
                local_ino=st1.st_ino,
                local_mtime_ns=st1.st_mtime_ns,
                mirrored=True,
                state="active",
            )
        },
    )
    assert store.save_fenced(cat, expected_generation=0) is True

    # Simulate crash: line2 was appended to events.jsonl before catalog.json was saved.
    line2 = b'{"n":2}\n'
    with open(events, "ab") as fh:
        fh.write(line2)

    loaded, rebuilt = store.load_or_rebuild("cs-1")
    assert rebuilt is False
    plan, reconciled = store.select_probe_plan("cs-1", loaded, now=1010.0, chunk=1024)
    assert reconciled is True
    assert len(plan.targets) == 1
    target = plan.targets[0]
    assert target.read_offset == len(line1) + len(line2)
    assert target.dev is None and target.ino is None  # forces remote continuity proof
    assert base64.b64decode(target.anchor_b64) == line1 + line2


def test_ordinary_plan_does_not_enumerate_local_session_state_or_quiet_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    events = tmp_path / "cs-1" / "session-state" / SID / "events.jsonl"
    events.parent.mkdir(parents=True)
    events.write_bytes(b'{"n":1}\n')
    st = events.stat()
    anc_off, anc_b64, head_b64 = ti.compute_file_anchors(events)

    entries: dict[str, ti.MirrorCursor] = {
        SID: ti.MirrorCursor(
            sid=SID,
            remote=ti.FileIncarnation(dev=1, ino=10, size=8, mtime="m1", ctime="c1"),
            committed_offset=8,
            read_offset=8,
            continuity_anchor_offset=anc_off,
            continuity_anchor_b64=anc_b64,
            head_anchor_b64=head_b64,
            local_size=8,
            local_ino=st.st_ino,
            local_mtime_ns=st.st_mtime_ns,
            mirrored=True,
            state="active",
        )
    }
    for idx in range(500):
        qsid = f"00000000-0000-0000-0000-{idx:012x}"
        entries[qsid] = ti.MirrorCursor(
            sid=qsid,
            remote=ti.FileIncarnation(dev=1, ino=1000 + idx, size=64, mtime="old", ctime="old"),
            mirrored=False,
            state="quiet",
        )
    cat = ti.VenueCatalog(
        codespace="cs-1",
        source_key=store.source_key("cs-1"),
        initialized=True,
        last_discovery_at=1000.0,
        last_quiet_verify_at=1000.0,
        entries=entries,
    )
    assert store.save_fenced(cat, expected_generation=0) is True

    # Guard: local session-state must NEVER be enumerated during steady-state planning or offsets().
    iterdir_calls: list[Path] = []
    real_iterdir = Path.iterdir

    def spy_iterdir(self: Path) -> Iterator[Path]:
        iterdir_calls.append(self)
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", spy_iterdir)

    mirror = tm.TranscriptMirror(root=tmp_path, clock=lambda: 1010.0)
    _, plan, _ = mirror.build_plan("cs-1")
    assert plan.discover_page is False
    assert plan.quiet_batch_sids == ()
    assert [t.sid for t in plan.targets] == [SID]
    assert mirror.offsets("cs-1") == {SID: 8}
    assert iterdir_calls == []


def test_rotating_quiet_verification_ring_advances_and_wraps(tmp_path: Path) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    qids = [f"00000000-0000-0000-0000-{i:012x}" for i in range(5)]
    cat = ti.VenueCatalog(
        codespace="cs-1",
        source_key=store.source_key("cs-1"),
        initialized=True,
        last_discovery_at=1000.0,
        last_quiet_verify_at=500.0,
        entries={
            q: ti.MirrorCursor(
                sid=q,
                remote=ti.FileIncarnation(dev=1, ino=i + 1, size=10, mtime="m", ctime="c"),
                mirrored=False,
                state="quiet",
            )
            for i, q in enumerate(qids)
        },
    )

    seen: list[str] = []
    for step in range(3):
        plan, _ = store.select_probe_plan(
            "cs-1",
            cat,
            now=1000.0 + step * 200.0,
            chunk=1024,
            discovery_interval_seconds=9999.0,
            quiet_verify_interval_seconds=100.0,
            quiet_verify_batch_size=2,
        )
        assert len(plan.quiet_batch_sids) == 2
        seen.extend(plan.quiet_batch_sids)
        cat.quiet_cursor_sid = plan.quiet_batch_sids[-1]
        cat.last_quiet_verify_at = 1000.0 + step * 200.0

    # 3 batches of 2 over 5 quiet entries covers every entry and wraps to qids[0].
    assert seen == [qids[0], qids[1], qids[2], qids[3], qids[4], qids[0]]


def test_active_session_retirement_respects_pending_bytes_and_push_debt(tmp_path: Path) -> None:
    now = [1000.0]
    mirror = tm.TranscriptMirror(
        root=tmp_path,
        retire_after_idle_polls=2,
        discovery_interval_seconds=9999.0,
        quiet_verify_interval_seconds=9999.0,
        clock=lambda: now[0],
    )
    store = mirror.index_store
    events = tmp_path / "cs-1" / "session-state" / SID / "events.jsonl"
    events.parent.mkdir(parents=True)
    events.write_bytes(b'{"a":1}\n')
    st = events.stat()
    anc_off, anc_b64, head_b64 = ti.compute_file_anchors(events)

    cat = ti.VenueCatalog(
        codespace="cs-1",
        source_key=store.source_key("cs-1"),
        initialized=True,
        last_discovery_at=1000.0,
        last_quiet_verify_at=1000.0,
        entries={
            SID: ti.MirrorCursor(
                sid=SID,
                remote=ti.FileIncarnation(dev=1, ino=1, size=8, mtime="m", ctime="c"),
                committed_offset=8,
                read_offset=8,
                continuity_anchor_offset=anc_off,
                continuity_anchor_b64=anc_b64,
                head_anchor_b64=head_b64,
                local_size=8,
                local_ino=st.st_ino,
                local_mtime_ns=st.st_mtime_ns,
                mirrored=True,
                state="active",
            )
        },
    )
    assert store.save_fenced(cat, expected_generation=0) is True

    # While push debt (.dirty) exists, idle polls do NOT retire the session.
    dirty = tmp_path / "cs-1.dirty"
    dirty.touch()
    for _ in range(3):
        c, plan, gen = mirror.build_plan("cs-1")
        parsed = tm.parse_indexed_output(tm._DONE + "\n")
        mirror._apply_parsed(
            "cs-1", c, parsed, plan=plan, now=now[0], on_write_start=None, require_complete=True,
        )
        store.save_fenced(c, expected_generation=gen)
        assert c.entries[SID].state == "active"

    # Once push debt clears, the next unchanged poll retires the idle session to quiet.
    dirty.unlink()
    c, plan, gen = mirror.build_plan("cs-1")
    parsed = tm.parse_indexed_output(tm._DONE + "\n")
    mirror._apply_parsed(
        "cs-1", c, parsed, plan=plan, now=now[0], on_write_start=None, require_complete=True,
    )
    store.save_fenced(c, expected_generation=gen)
    assert c.entries[SID].state == "quiet"
    assert SID in c.entries  # still retained for rotating quiet verification


def test_prune_if_clean_also_removes_index_and_pending_files(tmp_path: Path) -> None:
    mirror = tm.TranscriptMirror(root=tmp_path)
    (tmp_path / "cs-1" / "session-state" / SID).mkdir(parents=True)
    (tmp_path / "cs-1" / "session-state" / SID / "events.jsonl").write_bytes(b"{}\n")
    mirror.index_store.write_pending("cs-1", SID, b"partial")
    cat, _ = mirror.index_store.load_or_rebuild("cs-1")
    mirror.index_store.save_fenced(cat, expected_generation=0)

    assert mirror.index_store.index_dir("cs-1").exists()
    assert mirror.prune_if_clean("cs-1") is True
    assert not (tmp_path / "cs-1").exists()
    assert not mirror.index_store.index_dir("cs-1").exists()


def _git_bash() -> str | None:
    import os
    import shutil
    import sys

    if sys.platform != "win32":
        return shutil.which("bash")
    for base in (os.environ.get("ProgramFiles", ""), os.environ.get("ProgramW6432", "")):
        candidate = Path(base) / "Git" / "bin" / "bash.exe"
        if base and candidate.is_file():
            return str(candidate)
    return None


class _RealBashMgr:
    def __init__(self, home: Path) -> None:
        self.home = home

    async def exec(self, codespace: str, command: str, **_kw: object) -> object:
        import os
        import shlex
        import subprocess
        import types

        bash = _git_bash()
        assert bash is not None
        tokens = shlex.split(command)
        inner = tokens[-1] if len(tokens) >= 3 and tokens[0] == "bash" and tokens[1] == "-lc" else command
        proc = subprocess.run(
            [bash, "-s"],
            input=inner,
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(self.home)},
            check=False,
        )
        return types.SimpleNamespace(exit_code=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)

    async def disconnect(self, codespace: str) -> None:
        return None


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_s4b_over_limit_partial_line_and_new_session_and_quiet_append_and_producer_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    async def run_direct(manager: _RealBashMgr, codespace: str, command: str, **kw: object) -> object:
        return await manager.exec(codespace, command, **kw)

    monkeypatch.setattr(tm, "exec_with_retry", run_direct)

    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    ev1 = state / SID / "events.jsonl"
    ev1.write_bytes(b'{"s":1}\n')

    (state / SID2).mkdir(parents=True)
    ev2 = state / SID2 / "events.jsonl"
    ev2.write_bytes(b'{"old":1}\n')
    os.utime(ev2, (1_000_000, 1_000_000))

    now = [time.time()]
    pushes: list[str] = []
    mgr = _RealBashMgr(home)

    async def opener(_cs: str) -> _RealBashMgr:
        return mgr

    def ok_push(_src: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return True, "pushed"

    mirror = tm.TranscriptMirror(
        open_manager=opener,
        push=ok_push,
        root=tmp_path / "mirror",
        chunk=64,
        max_pending_bytes=100,
        discovery_interval_seconds=60.0,
        quiet_verify_interval_seconds=60.0,
        retire_after_idle_polls=2,
        clock=lambda: now[0],
    )

    def read_ev(sid: str) -> bytes:
        return (tmp_path / "mirror" / "cs-1" / "session-state" / sid / "events.jsonl").read_bytes()

    assert (await mirror("cs-1"))["changed"] == 1
    assert read_ev(SID) == b'{"s":1}\n'
    assert not (tmp_path / "mirror" / "cs-1" / "session-state" / SID2).exists()

    # Over-limit partial line (> 100 bytes with no newline) is reported and retained active.
    with open(ev1, "ab") as fh:
        fh.write(b'{"huge":"' + b"x" * 180)
    now[0] += 5.0
    await mirror("cs-1")
    now[0] += 5.0
    res_over = await mirror("cs-1")
    assert res_over.get("over_limit") == [SID]
    assert read_ev(SID) == b'{"s":1}\n'
    cat, _ = mirror.index_store.load_or_rebuild("cs-1")
    assert cat.entries[SID].pending_over_limit is True
    assert cat.entries[SID].state == "active"

    # Quiet historical session SID2 later appends -> caught by rotating quiet verification.
    with open(ev2, "ab") as fh:
        fh.write(b'{"woke":2}\n')
    now[0] += 120.0
    res_quiet = await mirror("cs-1")
    assert res_quiet["ok"] and res_quiet["changed"] == 1
    assert read_ev(SID2) == b'{"old":1}\n{"woke":2}\n'

    # New session SID3 created -> detected via root_sig change (metadata-only) and mirrored on next probe.
    (state / SID3).mkdir(parents=True)
    (state / SID3 / "events.jsonl").write_bytes(b'{"brand_new":3}\n')
    now[0] += 5.0
    res_disc = await mirror("cs-1")
    assert res_disc["ok"] and res_disc["changed"] == 0  # metadata-only: zero redundant transfers
    now[0] += 5.0
    res_new = await mirror("cs-1")
    assert res_new["ok"] and res_new["changed"] == 1
    assert read_ev(SID3) == b'{"brand_new":3}\n'

    # Producer catalog signal discovers a new session without directory enumeration.
    sid4 = "22222222-3333-4444-5555-666666666666"
    (state / sid4).mkdir(parents=True)
    (state / sid4 / "events.jsonl").write_bytes(b'{"prod":4}\n')
    (state / ".producer-catalog").write_text(f"{sid4}\n", encoding="utf-8")
    mirror_prod = tm.TranscriptMirror(
        open_manager=opener,
        push=ok_push,
        root=tmp_path / "mirror-prod",
        producer_catalog_rel=".producer-catalog",
        clock=lambda: now[0],
    )
    res_prod = await mirror_prod("cs-1")
    assert res_prod["ok"] and res_prod["changed"] == 1
    assert (
        tmp_path / "mirror-prod" / "cs-1" / "session-state" / sid4 / "events.jsonl"
    ).read_bytes() == b'{"prod":4}\n'


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_s4b_owner_replacement_and_corrupt_catalog_and_crash_recovery_real_bash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    async def run_direct(manager: _RealBashMgr, codespace: str, command: str, **kw: object) -> object:
        return await manager.exec(codespace, command, **kw)

    monkeypatch.setattr(tm, "exec_with_retry", run_direct)

    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    ev = state / SID / "events.jsonl"
    ev.write_bytes(b'{"step":1}\n')

    now = [time.time()]
    pushes: list[str] = []
    mgr = _RealBashMgr(home)

    async def opener(_cs: str) -> _RealBashMgr:
        return mgr

    def ok_push(_src: Path, label: str) -> tuple[bool, str]:
        pushes.append(label)
        return True, "pushed"

    def make_mirror() -> tm.TranscriptMirror:
        return tm.TranscriptMirror(
            open_manager=opener,
            push=ok_push,
            root=tmp_path / "mirror",
            discovery_interval_seconds=600.0,
            quiet_verify_interval_seconds=600.0,
            clock=lambda: now[0],
        )

    local_ev = tmp_path / "mirror" / "cs-1" / "session-state" / SID / "events.jsonl"

    m1 = make_mirror()
    assert (await m1("cs-1"))["changed"] == 1
    assert local_ev.read_bytes() == b'{"step":1}\n'

    # Crash after writing step 2 to local events.jsonl BEFORE catalog.json updated.
    with open(ev, "ab") as fh:
        fh.write(b'{"step":2}\n{"step":3}\n')
    with open(local_ev, "ab") as fh:
        fh.write(b'{"step":2}\n')
    (tmp_path / "mirror" / "cs-1.dirty").touch()

    m2 = make_mirror()
    now[0] += 10.0
    res_rec = await m2("cs-1")
    assert res_rec["ok"] and res_rec["changed"] == 1
    assert local_ev.read_bytes() == b'{"step":1}\n{"step":2}\n{"step":3}\n'
    assert not (tmp_path / "mirror" / "cs-1.dirty").exists()

    # Corrupt catalog.json while push debt is owed: rebuilds cleanly without losing data or debt.
    m2.index_store.catalog_path("cs-1").write_text("CORRUPT!", encoding="utf-8")
    (tmp_path / "mirror" / "cs-1.dirty").touch()
    with open(ev, "ab") as fh:
        fh.write(b'{"step":4}\n')
    m3 = make_mirror()
    now[0] += 10.0
    res_corrupt = await m3("cs-1")
    assert res_corrupt["ok"] and res_corrupt["changed"] == 1
    assert local_ev.read_bytes() == b'{"step":1}\n{"step":2}\n{"step":3}\n{"step":4}\n'
    assert not (tmp_path / "mirror" / "cs-1.dirty").exists()


def test_recovery_from_nonzero_generation_rejected_catalog_and_large_rebuild_cap(
    tmp_path: Path,
) -> None:
    store = ti.TranscriptIndexStore(tmp_path)
    events = tmp_path / "cs-1" / "session-state" / SID / "events.jsonl"
    events.parent.mkdir(parents=True)
    events.write_bytes(b'{"a":1}\n')

    # Rejected catalog with unsupported schema_version AND nonzero catalog_generation=7.
    cat_path = store.catalog_path("cs-1")
    cat_path.parent.mkdir(parents=True, exist_ok=True)
    cat_path.write_text(
        '{"schema_version": 999, "codespace": "cs-1", "catalog_generation": 7}',
        encoding="utf-8",
    )
    cat, rebuilt = store.load_or_rebuild("cs-1")
    assert rebuilt is True
    assert cat.catalog_generation == 7
    assert store.save_fenced(cat, expected_generation=cat.catalog_generation) is True
    assert cat.catalog_generation == 8
    assert store.current_generation("cs-1") == 8

    # Rejected catalog with mismatched source_key AND nonzero catalog_generation=12.
    cat_path.write_text(
        '{"schema_version": 1, "codespace": "cs-1", "source_key": "other", '
        '"catalog_generation": 12, "entries": {}}',
        encoding="utf-8",
    )
    cat2, rebuilt2 = store.load_or_rebuild("cs-1")
    assert rebuilt2 is True
    assert cat2.catalog_generation == 12
    assert store.save_fenced(cat2, expected_generation=cat2.catalog_generation) is True
    assert store.current_generation("cs-1") == 13

    # Rebuild with > MAX_ACTIVE_TARGETS_PER_PROBE mirrored sessions bounds immediate active set.
    total = ti.MAX_ACTIVE_TARGETS_PER_PROBE + 20
    for idx in range(total):
        sid_i = f"aaaa0000-0000-0000-0000-{idx:012x}"
        ev_i = tmp_path / "cs-big" / "session-state" / sid_i / "events.jsonl"
        ev_i.parent.mkdir(parents=True)
        ev_i.write_bytes(b'{"i":1}\n')
    big_cat, big_rebuilt = store.load_or_rebuild("cs-big")
    assert big_rebuilt is True
    active_count = sum(1 for c in big_cat.entries.values() if c.state == "active")
    quiet_count = sum(1 for c in big_cat.entries.values() if c.state == "quiet" and c.mirrored)
    assert active_count == ti.MAX_ACTIVE_TARGETS_PER_PROBE
    assert quiet_count == total - ti.MAX_ACTIVE_TARGETS_PER_PROBE
    plan, _ = store.select_probe_plan("cs-big", big_cat, now=1000.0, chunk=1024)
    assert len(plan.targets) == ti.MAX_ACTIVE_TARGETS_PER_PROBE


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_s4b_review_regressions_discovered_active_head_anchor_and_oversized_producer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os
    import time

    async def run_direct(manager: _RealBashMgr, codespace: str, command: str, **kw: object) -> object:
        return await manager.exec(codespace, command, **kw)

    monkeypatch.setattr(tm, "exec_with_retry", run_direct)

    home = tmp_path / "home"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    ev = state / SID / "events.jsonl"
    # Build > 96-byte content so head (32B) and tail (64B) are strictly disjoint.
    head_old = b'{"head":"OLD_HEADER_00000000000"}\n'
    tail_same = b'{"tail":"' + b"T" * 58 + b'"}\n'
    ev.write_bytes(head_old + tail_same)

    now = [time.time()]
    mgr = _RealBashMgr(home)

    async def opener(_cs: str) -> _RealBashMgr:
        return mgr

    def ok_push(_src: Path, _label: str) -> tuple[bool, str]:
        return True, "pushed"

    mirror = tm.TranscriptMirror(
        open_manager=opener,
        push=ok_push,
        root=tmp_path / "mirror",
        discovery_interval_seconds=600.0,
        quiet_verify_interval_seconds=600.0,
        clock=lambda: now[0],
    )
    local_ev = tmp_path / "mirror" / "cs-1" / "session-state" / SID / "events.jsonl"
    assert (await mirror("cs-1"))["changed"] == 1
    assert local_ev.read_bytes() == head_old + tail_same

    # 1. Growing same-inode copy-truncate/regrow that preserves tail_same (64B before old cursor)
    #    while changing head bytes AND growing longer: head-anchor check MUST trigger reset!
    head_new = b'{"head":"NEW_HEADER_99999999999"}\n'
    assert len(head_new) == len(head_old)
    extra = b'{"extra":1}\n'
    with open(ev, "r+b") as fh:
        fh.seek(0)
        fh.truncate(0)
        fh.write(head_new + tail_same + extra)
    st_cur = ev.stat()
    os.utime(ev, ns=(st_cur.st_atime_ns + 5_000_000_000, st_cur.st_mtime_ns + 5_000_000_000))
    now[0] += 10.0
    assert (await mirror("cs-1"))["changed"] == 1
    assert local_ev.read_bytes() == head_new + tail_same + extra

    # 2. Newly discovered active session via ===ACS_I (no initial chunk) must NOT be skipped
    #    on the subsequent probe.
    (state / SID2).mkdir(parents=True)
    ev2 = state / SID2 / "events.jsonl"
    ev2.write_bytes(b'{"later_page":2}\n')
    cat, gen_plan, gen = mirror.build_plan("cs-1")
    disc_out = tm.IndexedRemoteOutput(
        discovered=[
            tm.DiscoveredSession(
                sid=SID2,
                incarnation=ti.FileIncarnation(dev=999, ino=999, size=17, mtime="m", ctime="c"),
                mtime_epoch=int(now[0]),
            )
        ],
        complete=True,
    )
    mirror._apply_parsed(
        "cs-1", cat, disc_out, plan=gen_plan, now=now[0], on_write_start=None, require_complete=True,
    )
    mirror.index_store.save_fenced(cat, expected_generation=gen)
    assert cat.entries[SID2].state == "active"
    assert cat.entries[SID2].remote.dev is None
    now[0] += 10.0
    res_sid2 = await mirror("cs-1")
    assert res_sid2["ok"] and res_sid2["changed"] == 1
    assert (tmp_path / "mirror" / "cs-1" / "session-state" / SID2 / "events.jsonl").read_bytes() == b'{"later_page":2}\n'

    # 3. Oversized producer catalog (> discovery_page_size) must NOT be marked complete and
    #    must fall back to bounded compatibility discovery so later entries are discovered.
    home_p = tmp_path / "home-prod"
    state_p = home_p / ".copilot" / "session-state"
    state_p.mkdir(parents=True)
    prod_sids = [f"33330000-0000-0000-0000-{i:012x}" for i in range(4)]
    for psid in prod_sids:
        (state_p / psid).mkdir()
        (state_p / psid / "events.jsonl").write_bytes(f'{{"p":"{psid}"}}\n'.encode())
    (state_p / ".producer-catalog").write_text("\n".join(prod_sids) + "\n", encoding="utf-8")

    mgr_p = _RealBashMgr(home_p)

    async def opener_p(_cs: str) -> _RealBashMgr:
        return mgr_p

    mirror_p = tm.TranscriptMirror(
        open_manager=opener_p,
        push=ok_push,
        root=tmp_path / "mirror-prod-over",
        discovery_page_size=2,
        discovery_interval_seconds=10.0,
        producer_catalog_rel=".producer-catalog",
        clock=lambda: now[0],
    )
    # Run bounded passes; compatibility pagination discovers all 4 sessions beyond page_size=2.
    for _ in range(3):
        now[0] += 20.0
        await mirror_p("cs-p")
    cat_p, _ = mirror_p.index_store.load_or_rebuild("cs-p")
    assert cat_p.producer_catalog_sig == ""  # truncated producer catalog never saved as complete
    assert set(prod_sids).issubset(set(cat_p.entries))


@pytest.mark.skipif(_git_bash() is None, reason="needs a GNU bash")
async def test_s4b_round2_review_regressions_fair_rotation_overflow_watermark_empty_malformed_offloop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    import threading
    import time
    import types

    async def run_direct(manager: object, codespace: str, command: str, **kw: object) -> object:
        return await manager.exec(codespace, command, **kw)  # type: ignore[attr-defined]

    monkeypatch.setattr(tm, "exec_with_retry", run_direct)

    # 1. > 64 active sessions with 64 idle pending tails rotate fairly without starvation.
    store = ti.TranscriptIndexStore(tmp_path / "rot")
    entries: dict[str, ti.MirrorCursor] = {}
    for idx in range(ti.MAX_ACTIVE_TARGETS_PER_PROBE + 6):
        s_i = f"bbbb0000-0000-0000-0000-{idx:012x}"
        has_pend = idx < ti.MAX_ACTIVE_TARGETS_PER_PROBE
        if has_pend:
            store.write_pending("cs-rot", s_i, b'{"p":')
        entries[s_i] = ti.MirrorCursor(
            sid=s_i,
            remote=ti.FileIncarnation(dev=1, ino=idx + 1, size=5 if has_pend else 0, mtime="m", ctime="c"),
            committed_offset=0,
            read_offset=5 if has_pend else 0,
            pending_bytes=5 if has_pend else 0,
            mirrored=True,
            state="active",
            last_verified_at=100.0,
        )
    rot_cat = ti.VenueCatalog(
        codespace="cs-rot",
        source_key=store.source_key("cs-rot"),
        initialized=True,
        last_discovery_at=1000.0,
        last_quiet_verify_at=1000.0,
        entries=entries,
    )
    assert store.save_fenced(rot_cat, expected_generation=0) is True
    now_rot = [1000.0]
    m_rot = tm.TranscriptMirror(
        root=tmp_path / "rot",
        discovery_interval_seconds=9999.0,
        quiet_verify_interval_seconds=9999.0,
        clock=lambda: now_rot[0],
    )
    seen_sids: set[str] = set()
    for _ in range(2):
        now_rot[0] += 10.0
        c_r, p_r, g_r = m_rot.build_plan("cs-rot")
        seen_sids.update(t.sid for t in p_r.targets)
        m_rot._apply_parsed(
            "cs-rot", c_r, tm.parse_indexed_output(tm._DONE + "\n"),
            plan=p_r, now=now_rot[0], on_write_start=None, require_complete=True,
        )
        store.save_fenced(c_r, expected_generation=g_r)
    assert seen_sids == set(entries.keys())

    # 2. Resumable overflow scan reaches terminator of a 241-byte over-limit line and resumes
    #    normal whole-line mirroring on following lines.
    home = tmp_path / "home-over"
    state = home / ".copilot" / "session-state"
    (state / SID).mkdir(parents=True)
    ev = state / SID / "events.jsonl"
    ev.write_bytes(b'{"before":1}\n')
    now = [time.time()]
    mgr = _RealBashMgr(home)

    async def opener(_cs: str) -> _RealBashMgr:
        return mgr

    def ok_push(_src: Path, _label: str) -> tuple[bool, str]:
        return True, "pushed"

    m_over = tm.TranscriptMirror(
        open_manager=opener,
        push=ok_push,
        root=tmp_path / "mirror-over",
        chunk=64,
        max_pending_bytes=100,
        discovery_interval_seconds=600.0,
        quiet_verify_interval_seconds=600.0,
        clock=lambda: now[0],
    )
    local_ev = tmp_path / "mirror-over" / "cs-1" / "session-state" / SID / "events.jsonl"
    assert (await m_over("cs-1"))["changed"] == 1
    assert local_ev.read_bytes() == b'{"before":1}\n'

    huge_line = b'{"huge":"' + b"X" * 230 + b'"}\n'
    assert len(huge_line) == 242
    with open(ev, "ab") as fh:
        fh.write(huge_line + b'{"after":2}\n')

    saw_over = False
    for _ in range(8):
        now[0] += 5.0
        res = await m_over("cs-1")
        if res.get("over_limit") == [SID]:
            saw_over = True
        if local_ev.read_bytes() == b'{"before":1}\n{"after":2}\n':
            break
    assert saw_over is True
    assert local_ev.read_bytes() == b'{"before":1}\n{"after":2}\n'
    cat_after, _ = m_over.index_store.load_or_rebuild("cs-1")
    assert cat_after.entries[SID].pending_over_limit is False

    # 3. Delayed discovery watermark preserves eligibility for a new session created after init
    #    even when paged discovery reaches it > active_minutes later, while old initial history stays quiet.
    now_wm = [100_000.0]
    m_wm = tm.TranscriptMirror(root=tmp_path / "wm", active_minutes=30, clock=lambda: now_wm[0])
    cat_wm, plan_wm, gen_wm = m_wm.build_plan("cs-wm")
    # Initialize watermark at t=100_000 (watermark = 98_200).
    m_wm._apply_parsed(
        "cs-wm", cat_wm, tm.IndexedRemoteOutput(complete=True),
        plan=plan_wm, now=now_wm[0], on_write_start=None, require_complete=True,
    )
    m_wm.index_store.save_fenced(cat_wm, expected_generation=gen_wm)
    # 80 minutes later (t=104_800), page discovers a session written at t=100_100 (after init)
    # and a genuinely old session written at t=50_000 (before watermark).
    now_wm[0] += 4800.0
    cat_wm2, plan_wm2, gen_wm2 = m_wm.build_plan("cs-wm")
    m_wm._apply_parsed(
        "cs-wm",
        cat_wm2,
        tm.IndexedRemoteOutput(
            discovered=[
                tm.DiscoveredSession(
                    sid=SID,
                    incarnation=ti.FileIncarnation(dev=1, ino=1, size=20, mtime="m", ctime="c"),
                    mtime_epoch=100_100,
                ),
                tm.DiscoveredSession(
                    sid=SID2,
                    incarnation=ti.FileIncarnation(dev=1, ino=2, size=20, mtime="m", ctime="c"),
                    mtime_epoch=50_000,
                ),
            ],
            complete=True,
        ),
        plan=plan_wm2,
        now=now_wm[0],
        on_write_start=None,
        require_complete=True,
    )
    assert cat_wm2.entries[SID].state == "active" and cat_wm2.entries[SID].remote.dev is None
    assert cat_wm2.entries[SID2].state == "quiet" and cat_wm2.entries[SID2].remote.dev == 1

    # 4. Empty exit-0 read and malformed-chunk response both fail without committing or clearing debt.
    class _FixedMgr:
        def __init__(self, stdout: str) -> None:
            self.stdout = stdout

        async def exec(self, codespace: str, command: str, **_kw: object) -> object:
            return types.SimpleNamespace(exit_code=0, stdout=self.stdout, stderr="")

        async def disconnect(self, codespace: str) -> None:
            return None

    debt_root = tmp_path / "debt-guards"
    (debt_root / "cs-d" / "session-state" / SID).mkdir(parents=True)
    (debt_root / "cs-d" / "session-state" / SID / "events.jsonl").write_bytes(b'{"a":1}\n')
    dirty_d = debt_root / "cs-d.dirty"
    dirty_d.touch()
    pushed_d: list[str] = []

    def push_d(_src: Path, label: str) -> tuple[bool, str]:
        pushed_d.append(label)
        return True, "pushed"

    fixed = _FixedMgr("")  # exit 0, empty stdout (missing ===ACS_T_DONE)

    async def open_fixed(_cs: str) -> _FixedMgr:
        return fixed

    m_debt = tm.TranscriptMirror(open_manager=open_fixed, push=push_d, root=debt_root)
    res_empty = await m_debt("cs-d")
    assert res_empty["ok"] is False and "incomplete" in res_empty["detail"]
    assert dirty_d.exists() and pushed_d == []

    # Response with one valid chunk AND one malformed chunk + valid ===ACS_T_DONE is rejected whole.
    b2_b64 = base64.b64encode(b'{"b":2}\n').decode()
    fixed.stdout = (
        f"{tm._HEAD}{SID} 8 16 0\n{b2_b64}\n"
        f"{tm._HEAD}{SID2} 0 5 0\n!!!not-base64!!!\n"
        f"{tm._DONE}\n"
    )
    res_mal = await m_debt("cs-d")
    assert res_mal["ok"] is False and "malformed" in res_mal["detail"]
    assert dirty_d.exists() and pushed_d == []
    assert (debt_root / "cs-d" / "session-state" / SID / "events.jsonl").read_bytes() == b'{"a":1}\n'

    # 5. build_plan() runs off the Connection Owner event loop (does not block concurrent coroutines).
    main_tid = threading.get_ident()
    plan_tids: list[int] = []
    orig_build = m_debt.build_plan

    def tracked_build(cs: str, *, force_discovery: bool = False) -> tuple[ti.VenueCatalog, ti.ProbePlan, int]:
        plan_tids.append(threading.get_ident())
        return orig_build(cs, force_discovery=force_discovery)

    monkeypatch.setattr(m_debt, "build_plan", tracked_build)
    fixed.stdout = f"{tm._DONE}\n"
    await asyncio.gather(m_debt("cs-d"), asyncio.sleep(0))
    assert len(plan_tids) == 1 and plan_tids[0] != main_tid

    # 6. Round-3 regressions:
    #    (a) Full wrapped SSH command with max active + quiet targets stays < 32,767 chars (Windows cap).
    from remote_login_shell import wrap_login_shell

    big_store = ti.TranscriptIndexStore(tmp_path / "cmdcap")
    big_entries: dict[str, ti.MirrorCursor] = {}
    sample_100 = b'{"x":"' + b"A" * 91 + b'"}\n'
    for idx in range(70):
        s_i = f"cccc0000-0000-0000-0000-{idx:012x}"
        ev_i = tmp_path / "cmdcap" / "cs-cap" / "session-state" / s_i / "events.jsonl"
        ev_i.parent.mkdir(parents=True)
        ev_i.write_bytes(sample_100)
        st_i = ev_i.stat()
        a_off, a_b64, h_b64 = ti.compute_file_anchors(ev_i)
        big_entries[s_i] = ti.MirrorCursor(
            sid=s_i,
            remote=ti.FileIncarnation(
                dev=849030311,
                ino=1000000000000 + idx,
                size=st_i.st_size,
                mtime="2026-12-18 18:00:00.123456789 -0800",
                ctime="2026-12-18 18:00:00.123456789 -0800",
            ),
            committed_offset=st_i.st_size,
            read_offset=st_i.st_size,
            continuity_anchor_offset=a_off,
            continuity_anchor_b64=a_b64,
            head_anchor_b64=h_b64,
            local_size=st_i.st_size,
            local_ino=st_i.st_ino,
            local_mtime_ns=st_i.st_mtime_ns,
            mirrored=True,
            state="active" if idx < 30 else "quiet",
        )
    big_cat = ti.VenueCatalog(
        codespace="cs-cap",
        source_key=big_store.source_key("cs-cap"),
        initialized=True,
        last_discovery_at=100.0,
        last_quiet_verify_at=100.0,
        entries=big_entries,
    )
    cap_plan, cap_rec = big_store.select_probe_plan("cs-cap", big_cat, now=500.0, chunk=4 * 1024 * 1024)
    assert cap_rec is False and all(t.anchor_b64 and t.head_b64 for t in cap_plan.targets)
    assert len(cap_plan.quiet_batch_sids) == ti.DEFAULT_QUIET_VERIFY_BATCH_SIZE
    wrapped_cmd = wrap_login_shell(tm.indexed_remote_script(cap_plan))
    assert len(wrapped_cmd) < 30_000

    #    (b) Producer catalog listing a session before events.jsonl exists must NOT lock in producer_sig.
    home_mp = tmp_path / "home-mp"
    state_mp = home_mp / ".copilot" / "session-state"
    (state_mp / SID).mkdir(parents=True)
    (state_mp / ".producer-catalog").write_text(f"{SID}\n", encoding="utf-8")
    mgr_mp = _RealBashMgr(home_mp)

    async def opener_mp(_cs: str) -> _RealBashMgr:
        return mgr_mp

    m_mp = tm.TranscriptMirror(
        open_manager=opener_mp, push=ok_push, root=tmp_path / "mirror-mp",
        producer_catalog_rel=".producer-catalog", clock=lambda: now[0],
    )
    await m_mp("cs-mp")
    cat_mp, _ = m_mp.index_store.load_or_rebuild("cs-mp")
    assert cat_mp.producer_catalog_sig == ""
    (state_mp / SID / "events.jsonl").write_bytes(b'{"appeared":1}\n')
    now[0] += 5.0
    await m_mp("cs-mp")  # discovers SID as active via metadata-only producer read
    now[0] += 5.0
    res_mp = await m_mp("cs-mp")  # probes SID directly and mirrors its content
    assert res_mp["ok"] and res_mp["changed"] == 1

    #    (c) Partial line followed by whole line after overflow skip preserves exact continuity anchor
    #        (no duplicate pending bytes -> next append does NOT false-reset).
    with open(ev, "ab") as fh:
        fh.write(b'{"part":')
    now[0] += 5.0
    await m_over("cs-1")
    with open(ev, "ab") as fh:
        fh.write(b'3}\n')
    now[0] += 5.0
    res_p3 = await m_over("cs-1")
    assert res_p3["ok"] and res_p3["changed"] == 1
    with open(ev, "ab") as fh:
        fh.write(b'{"next":4}\n')
    now[0] += 5.0
    res_p4 = await m_over("cs-1")
    assert res_p4["ok"] and res_p4["changed"] == 1
    assert local_ev.read_bytes() == b'{"before":1}\n{"after":2}\n{"part":3}\n{"next":4}\n'

    #    (d) Clock advancing during SSH read still uses planning timestamp so t+120 runs on schedule.
    sched_now = [1000.0]

    class _SlowReadMgr:
        async def exec(self, codespace: str, command: str, **_kw: object) -> object:
            sched_now[0] += 2.0  # 2s elapsed during remote SSH exec
            return types.SimpleNamespace(exit_code=0, stdout=f"{tm._DONE}\n", stderr="")

        async def disconnect(self, codespace: str) -> None:
            return None

    async def open_slow(_cs: str) -> _SlowReadMgr:
        return _SlowReadMgr()

    m_sched = tm.TranscriptMirror(
        open_manager=open_slow, push=ok_push, root=tmp_path / "sched",
        discovery_interval_seconds=120.0, quiet_verify_interval_seconds=120.0,
        clock=lambda: sched_now[0],
    )
    await m_sched("cs-s")
    cat_s, _ = m_sched.index_store.load_or_rebuild("cs-s")
    assert cat_s.last_discovery_at == 1000.0
    assert cat_s.last_quiet_verify_at == 1000.0
    sched_now[0] = 1120.0
    _, plan_due, _ = m_sched.build_plan("cs-s")
    assert plan_due.discover_page is True

    # 7. Round-4 regressions:
    #    (a) Same-size middle-only overwrite (head 32B & tail 64B identical) resets & replaces.
    home_r4 = tmp_path / "home-r4"
    state_r4 = home_r4 / ".copilot" / "session-state"
    (state_r4 / SID).mkdir(parents=True)
    ev_r4 = state_r4 / SID / "events.jsonl"
    mid_head = b'{"h":"' + b"H" * 30 + b'"}\n'
    mid_tail = b'{"t":"' + b"T" * 64 + b'"}\n'
    ev_r4.write_bytes(mid_head + b'{"m":"OLD_MID"}\n' + mid_tail)
    mgr_r4 = _RealBashMgr(home_r4)

    async def opener_r4(_cs: str) -> _RealBashMgr:
        return mgr_r4

    m_r4 = tm.TranscriptMirror(
        open_manager=opener_r4, push=ok_push, root=tmp_path / "mirror-r4",
        discovery_interval_seconds=600.0, quiet_verify_interval_seconds=600.0,
        clock=lambda: now[0],
    )
    local_r4 = tmp_path / "mirror-r4" / "cs-r4" / "session-state" / SID / "events.jsonl"
    assert (await m_r4("cs-r4"))["changed"] == 1
    assert local_r4.read_bytes() == mid_head + b'{"m":"OLD_MID"}\n' + mid_tail
    import os

    with open(ev_r4, "r+b") as rw_r4:
        rw_r4.seek(len(mid_head))
        rw_r4.write(b'{"m":"NEW_MID"}\n')
    st_r4 = ev_r4.stat()
    os.utime(ev_r4, ns=(st_r4.st_atime_ns + 5_000_000_000, st_r4.st_mtime_ns + 5_000_000_000))
    now[0] += 5.0
    assert (await m_r4("cs-r4"))["changed"] == 1
    assert local_r4.read_bytes() == mid_head + b'{"m":"NEW_MID"}\n' + mid_tail

    #    (b) Short-first-record overflow (chunk=8, max_pending_bytes=10, 72B line) advances
    #        cleanly to the newline without false head-anchor reset cycling.
    home_sf = tmp_path / "home-sf"
    state_sf = home_sf / ".copilot" / "session-state"
    (state_sf / SID).mkdir(parents=True)
    ev_sf = state_sf / SID / "events.jsonl"
    ev_sf.write_bytes(b'{"x":"' + b"A" * 63 + b'"}\n' + b'{"ok":1}\n')
    mgr_sf = _RealBashMgr(home_sf)

    async def opener_sf(_cs: str) -> _RealBashMgr:
        return mgr_sf

    m_sf = tm.TranscriptMirror(
        open_manager=opener_sf, push=ok_push, root=tmp_path / "mirror-sf",
        chunk=8, max_pending_bytes=10,
        discovery_interval_seconds=600.0, quiet_verify_interval_seconds=600.0,
        clock=lambda: now[0],
    )
    local_sf = tmp_path / "mirror-sf" / "cs-sf" / "session-state" / SID / "events.jsonl"
    for _ in range(14):
        now[0] += 5.0
        await m_sf("cs-sf")
        if local_sf.is_file() and local_sf.read_bytes() == b'{"ok":1}\n':
            break
    assert local_sf.read_bytes() == b'{"ok":1}\n'

    #    (c) Failed tail read during reset omits completion marker & preserves local mirror/debt.
    import subprocess
    import sys

    fail_bin = tmp_path / "fail-tail"
    fail_bin.mkdir()
    (fail_bin / "tail").write_bytes(b"#!/bin/sh\nexit 1\n")
    (fail_bin / "tail").chmod(0o755)
    bash = _git_bash()
    assert bash is not None
    fail_posix = (
        f"/{str(fail_bin.resolve())[0].lower()}{str(fail_bin.resolve())[2:].replace(chr(92), '/')}"
        if sys.platform == "win32"
        else str(fail_bin)
    )
    ev_r4.write_bytes(b'{"shrunk":1}\n')
    _, p_fail, _ = m_r4.build_plan("cs-r4")
    sc_fail = f'export PATH="{fail_posix}:$PATH"\n{tm.indexed_remote_script(p_fail)}'
    proc_fail = subprocess.run(
        [bash, "-s"], input=sc_fail, capture_output=True, text=True,
        env={**os.environ, "HOME": str(home_r4)}, check=False,
    )
    assert proc_fail.returncode != 0
    assert tm._DONE not in proc_fail.stdout
    assert tm.parse_indexed_output(proc_fail.stdout).chunks == []

    # 8. Round-5 regressions:
    #    (a) Torn trailing line trimmed during both rebuild_from_mirror and validate_local_cursor.
    torn_store = ti.TranscriptIndexStore(tmp_path / "torn")
    torn_ev = tmp_path / "torn" / "cs-t" / "session-state" / SID / "events.jsonl"
    torn_ev.parent.mkdir(parents=True)
    torn_ev.write_bytes(b'{"ok":1}\n{"torn":')
    torn_cat, _ = torn_store.load_or_rebuild("cs-t")
    assert torn_ev.read_bytes() == b'{"ok":1}\n'
    assert torn_cat.entries[SID].committed_offset == 9
    assert torn_store.save_fenced(torn_cat, expected_generation=0) is True
    with open(torn_ev, "ab") as torn_fh:
        torn_fh.write(b'{"torn2":')
    torn_cat2, _ = torn_store.load_or_rebuild("cs-t")
    assert torn_store.validate_local_cursor("cs-t", torn_cat2.entries[SID]) is False
    assert torn_ev.read_bytes() == b'{"ok":1}\n'

    #    (b) Missing .part after overflow skip clears remote_base_offset & anchors (forces clean reset).
    miss_cur = ti.MirrorCursor(
        sid=SID,
        remote=ti.FileIncarnation(dev=1, ino=2, size=500, mtime="m", ctime="c"),
        committed_offset=9,
        read_offset=315,
        remote_base_offset=300,
        pending_bytes=6,
        continuity_anchor_offset=251,
        continuity_anchor_b64="AAAA",
        head_anchor_b64="BBBB",
        local_size=9,
        local_ino=torn_ev.stat().st_ino,
        local_mtime_ns=torn_ev.stat().st_mtime_ns,
        mirrored=True,
        state="active",
    )
    assert torn_store.validate_local_cursor("cs-t", miss_cur) is False
    assert miss_cur.remote_base_offset == 0 and miss_cur.continuity_anchor_b64 == "" and miss_cur.remote.dev is None

    #    (c) Backlogged same-size replacement (matching GNU stat dev & ino, mutated timestamps)
    #        & non-cold oversized producer catalog zero-payload check.
    bl_stat = subprocess.run(
        [bash, "-c", f"cd ~/.copilot/session-state && stat -c '%d %i' -- {SID}/events.jsonl"],
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_r4)}, check=True,
    ).stdout.split()
    bl_dev, bl_ino = int(bl_stat[0]), int(bl_stat[1])
    bl_target = ti.RemoteProbeTarget(
        sid=SID, read_offset=10, limit=16, mirrored=True,
        dev=bl_dev, ino=bl_ino, size=len(ev_r4.read_bytes()), mtime="old-mt", ctime="old-ct",
        anchor_offset=0, anchor_len=10, anchor_b64=base64.b64encode(ev_r4.read_bytes()[:10]).decode(),
        head_len=10, head_b64=base64.b64encode(ev_r4.read_bytes()[:10]).decode(),
        workspace_needed=False, is_active=True,
    )
    bl_plan = ti.ProbePlan(
        targets=(bl_target,), expected_root_sig="", expected_producer_sig="",
        discover_page=False, discovery_after_sid="", discovery_page_size=10,
        quiet_batch_sids=(), cold_init=False,
    )
    bl_out = subprocess.run(
        [bash, "-s"], input=tm.indexed_remote_script(bl_plan),
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_r4)}, check=True,
    ).stdout
    bl_parsed = tm.parse_indexed_output(bl_out)
    assert bl_parsed.chunks and bl_parsed.chunks[0][3] is True  # reset=True

    # Non-cold oversized producer catalog emits metadata only (0 payload bytes for unprobed sessions).
    for psid in (SID, SID2, SID3):
        (state_mp / psid).mkdir(exist_ok=True)
        (state_mp / psid / "events.jsonl").write_bytes(b'{"p":1}\n')
    (state_mp / ".producer-catalog").write_text(f"{SID}\n{SID2}\n{SID3}\n", encoding="utf-8")
    prod_noncold = ti.ProbePlan(
        targets=(), expected_root_sig="", expected_producer_sig="",
        discover_page=False, discovery_after_sid="", discovery_page_size=2,
        quiet_batch_sids=(), cold_init=False,
    )
    prod_out = subprocess.run(
        [bash, "-s"],
        input=tm.indexed_remote_script(prod_noncold, producer_catalog_rel=".producer-catalog"),
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_mp)}, check=True,
    ).stdout
    prod_parsed = tm.parse_indexed_output(prod_out)
    assert prod_parsed.chunks == [] and len(prod_parsed.discovered) >= 2

    # 9. Round-6 regression: push_owed() after restart normalizes a torn trailing record
    #    before uploading and clearing .dirty (without contacting the CodeSpace).
    owed_root = tmp_path / "owed-torn"
    owed_ev = owed_root / "cs-ow" / "session-state" / SID / "events.jsonl"
    owed_ev.parent.mkdir(parents=True)
    owed_ev.write_bytes(b'{"complete":1}\n')
    owed_store = ti.TranscriptIndexStore(owed_root)
    owed_cat, _ = owed_store.load_or_rebuild("cs-ow")
    assert owed_store.save_fenced(owed_cat, expected_generation=0) is True
    # Simulate interrupted write leaving a torn final line + .dirty before restart.
    with open(owed_ev, "ab") as owed_fh:
        owed_fh.write(b'{"unfinished":')
    (owed_root / "cs-ow.dirty").touch()

    uploaded_bytes: list[bytes] = []

    def capture_push(source: Path, _label: str) -> tuple[bool, str]:
        uploaded_bytes.append((source / "session-state" / SID / "events.jsonl").read_bytes())
        return True, "pushed"

    restarted_owed = tm.TranscriptMirror(push=capture_push, root=owed_root)
    res_ow = await restarted_owed.push_owed("cs-ow")
    assert res_ow["ok"] is True
    assert uploaded_bytes == [b'{"complete":1}\n']
    assert owed_ev.read_bytes() == b'{"complete":1}\n'
    assert not (owed_root / "cs-ow.dirty").exists()

    # 10. Round-7 regressions:
    #     (a) Unmirrored offset-0 cursor adopts an existing local file left by a first-write crash.
    fw_store = ti.TranscriptIndexStore(tmp_path / "fw")
    fw_ev = tmp_path / "fw" / "cs-fw" / "session-state" / SID / "events.jsonl"
    fw_ev.parent.mkdir(parents=True)
    fw_ev.write_bytes(b'{"first":1}\n')
    fw_cur = ti.MirrorCursor(sid=SID, mirrored=False, committed_offset=0, read_offset=0, state="active")
    assert fw_store.validate_local_cursor("cs-fw", fw_cur) is False
    assert fw_cur.mirrored is True and fw_cur.committed_offset == 12

    #     (b) Byte-budget-limited rotation preserves oldest-first verification order so lexically
    #         last 64-char SID is not starved when fewer than MAX_ACTIVE fit in MAX_ACTIVE_PAYLOAD_BYTES.
    bud_store = ti.TranscriptIndexStore(tmp_path / "bud")
    bud_sids = [f"{i:02d}" + "x" * 62 for i in range(ti.MAX_ACTIVE_TARGETS_PER_PROBE)]
    bud_entries: dict[str, ti.MirrorCursor] = {}
    for idx, s in enumerate(bud_sids):
        bev = tmp_path / "bud" / "cs-bud" / "session-state" / s / "events.jsonl"
        bev.parent.mkdir(parents=True)
        bev.write_bytes(sample_100)
        bst = bev.stat()
        ba_off, ba_b64, bh_b64 = ti.compute_file_anchors(bev)
        bud_entries[s] = ti.MirrorCursor(
            sid=s,
            remote=ti.FileIncarnation(
                dev=1, ino=idx + 1, size=bst.st_size,
                mtime="2026-12-18 18:00:00.123456789 -0800",
                ctime="2026-12-18 18:00:00.123456789 -0800",
            ),
            committed_offset=bst.st_size, read_offset=bst.st_size,
            continuity_anchor_offset=ba_off, continuity_anchor_b64=ba_b64, head_anchor_b64=bh_b64,
            local_size=bst.st_size, local_ino=bst.st_ino, local_mtime_ns=bst.st_mtime_ns,
            mirrored=True, state="active", last_verified_at=10.0,
        )
    bud_cat = ti.VenueCatalog(
        codespace="cs-bud", source_key=bud_store.source_key("cs-bud"),
        initialized=True, last_discovery_at=1000.0, last_quiet_verify_at=1000.0, entries=bud_entries,
    )
    p1, bud_rec1 = bud_store.select_probe_plan("cs-bud", bud_cat, now=1010.0, chunk=1024)
    assert bud_rec1 is False and len(p1.targets) < len(bud_sids)
    assert bud_sids[-1] not in {t.sid for t in p1.targets}
    for t in p1.targets:
        bud_cat.entries[t.sid].last_verified_at = 1010.0
    p2, bud_rec2 = bud_store.select_probe_plan("cs-bud", bud_cat, now=1020.0, chunk=1024)
    assert bud_rec2 is False and bud_sids[-1] in {t.sid for t in p2.targets}

    #     (c) Normal mirror pass normalizes an unindexed torn file when .dirty pre-existed.
    norm_root = tmp_path / "norm-dirty"
    norm_ev = norm_root / "cs-nd" / "session-state" / SID2 / "events.jsonl"
    norm_ev.parent.mkdir(parents=True)
    norm_ev.write_bytes(b'{"good":1}\n{"torn":')
    (norm_root / "cs-nd.dirty").touch()
    norm_store = ti.TranscriptIndexStore(norm_root)
    norm_cat = ti.VenueCatalog(
        codespace="cs-nd", source_key=norm_store.source_key("cs-nd"),
        initialized=True, last_discovery_at=1000.0, last_quiet_verify_at=1000.0, entries={},
    )
    assert norm_store.save_fenced(norm_cat, expected_generation=0) is True
    norm_pushed: list[bytes] = []

    def norm_push(source: Path, _label: str) -> tuple[bool, str]:
        norm_pushed.append((source / "session-state" / SID2 / "events.jsonl").read_bytes())
        return True, "pushed"

    fixed.stdout = f"{tm._DONE}\n"
    m_nd = tm.TranscriptMirror(open_manager=open_fixed, push=norm_push, root=norm_root)
    res_nd = await m_nd("cs-nd")
    assert res_nd["ok"] is True
    assert norm_pushed == [b'{"good":1}\n']
    assert not (norm_root / "cs-nd.dirty").exists()

    #     (d) Root-directory change on a non-cold poll is metadata-only (zero payload bytes or
    #         workspace rewrites for known recent sessions outside target_set).
    rc_plan = ti.ProbePlan(
        targets=(), expected_root_sig="stale-root-sig", expected_producer_sig="",
        discover_page=False, discovery_after_sid="", discovery_page_size=10,
        quiet_batch_sids=(), cold_init=False,
    )
    rc_out = subprocess.run(
        [bash, "-s"], input=tm.indexed_remote_script(rc_plan),
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_r4)}, check=True,
    ).stdout
    rc_parsed = tm.parse_indexed_output(rc_out)
    assert rc_parsed.chunks == [] and rc_parsed.workspaces == {} and len(rc_parsed.discovered) >= 1

    #     (e) Concurrent append between stat and read is capped at min(lim, sz - off),
    #         never exceeding the reported snapshot size.
    grow_bin = tmp_path / "grow-tail"
    grow_bin.mkdir()
    real_tail = subprocess.run(
        [bash, "-c", "command -v tail"], capture_output=True, text=True, check=True,
    ).stdout.strip()
    ev_grow_posix = (
        f"/{str(ev_r4.resolve())[0].lower()}{str(ev_r4.resolve())[2:].replace(chr(92), '/')}"
        if sys.platform == "win32"
        else str(ev_r4)
    )
    ev_r4.write_bytes(b'{"a":1}\n')
    (grow_bin / "tail").write_bytes(
        (
            "#!/bin/sh\n"
            f'printf \'{{"grew":2}}\\n\' >> "{ev_grow_posix}"\n'
            f'exec "{real_tail}" "$@"\n'
        ).encode("utf-8")
    )
    (grow_bin / "tail").chmod(0o755)
    grow_posix = (
        f"/{str(grow_bin.resolve())[0].lower()}{str(grow_bin.resolve())[2:].replace(chr(92), '/')}"
        if sys.platform == "win32"
        else str(grow_bin)
    )
    grow_target = ti.RemoteProbeTarget(
        sid=SID, read_offset=0, limit=1024, mirrored=True,
        dev=None, ino=None, size=None, mtime="", ctime="",
        anchor_offset=0, anchor_len=0, anchor_b64="",
        head_len=0, head_b64="", workspace_needed=False, is_active=True,
    )
    grow_plan = ti.ProbePlan(
        targets=(grow_target,), expected_root_sig="", expected_producer_sig="",
        discover_page=False, discovery_after_sid="", discovery_page_size=10,
        quiet_batch_sids=(), cold_init=False,
    )
    grow_out = subprocess.run(
        [bash, "-s"],
        input=f'export PATH="{grow_posix}:$PATH"\n{tm.indexed_remote_script(grow_plan)}',
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_r4)}, check=True,
    ).stdout
    grow_parsed = tm.parse_indexed_output(grow_out)
    assert len(grow_parsed.chunks) == 1
    assert grow_parsed.chunks[0][2] == 8 and grow_parsed.chunks[0][4] == b'{"a":1}\n'

    #     (f) Transient os.replace failure in save_fenced leaves cached generation unchanged;
    #         legacy offsets() reconciles append-before-catalog crash without iterdir().
    flaky_store = ti.TranscriptIndexStore(tmp_path / "flaky-save")
    flaky_cat, _ = flaky_store.load_or_rebuild("cs-f")
    assert flaky_store.save_fenced(flaky_cat, expected_generation=0) is True
    assert flaky_cat.catalog_generation == 1
    real_replace = os.replace

    def boom_replace(src: object, dst: object) -> None:
        raise OSError("transient disk error")

    monkeypatch.setattr(os, "replace", boom_replace)
    try:
        flaky_store.save_fenced(flaky_cat, expected_generation=1)
        raise AssertionError("expected OSError")
    except OSError:
        pass
    monkeypatch.setattr(os, "replace", real_replace)
    assert flaky_cat.catalog_generation == 1
    assert flaky_store.save_fenced(flaky_cat, expected_generation=1) is True
    assert flaky_cat.catalog_generation == 2

    leg_root = tmp_path / "legacy-rec"
    leg_mirror = tm.TranscriptMirror(root=leg_root)
    a1_b64 = base64.b64encode(b'{"a":1}\n').decode()
    assert leg_mirror.apply("cs-l", f"{tm._HEAD}{SID} 0 8 0\n{a1_b64}\n") == {SID: ["events.jsonl"]}
    # Simulate crash appending 8 more bytes locally without updating catalog.json.
    leg_ev = leg_root / "cs-l" / "session-state" / SID / "events.jsonl"
    with open(leg_ev, "ab") as leg_fh:
        leg_fh.write(b'{"b":2}\n')
    assert leg_mirror.offsets("cs-l") == {SID: 16}
    c3_b64 = base64.b64encode(b'{"c":3}\n').decode()
    assert leg_mirror.apply("cs-l", f"{tm._HEAD}{SID} 16 24 0\n{c3_b64}\n") == {SID: ["events.jsonl"]}
    assert leg_ev.read_bytes() == b'{"a":1}\n{"b":2}\n{"c":3}\n'

    #     (g) Unavailable remote session-state exits nonzero without _DONE (active sessions do not retire),
    #         and producer catalog handles an unterminated final SID line without trailing newline.
    missing_home = tmp_path / "no-session-state"
    missing_home.mkdir()
    miss_proc = subprocess.run(
        [bash, "-s"], input=tm.indexed_remote_script(grow_plan),
        capture_output=True, text=True, env={**os.environ, "HOME": str(missing_home)}, check=False,
    )
    assert miss_proc.returncode != 0 and tm._DONE not in miss_proc.stdout

    home_eof = tmp_path / "home-eof"
    state_eof = home_eof / ".copilot" / "session-state"
    (state_eof / SID).mkdir(parents=True)
    (state_eof / SID / "events.jsonl").write_bytes(b'{"eof":1}\n')
    (state_eof / ".producer-catalog").write_bytes(SID.encode("ascii"))  # no trailing newline
    eof_plan = ti.ProbePlan(
        targets=(), expected_root_sig="", expected_producer_sig="",
        discover_page=False, discovery_after_sid="", discovery_page_size=10,
        quiet_batch_sids=(), cold_init=True,
    )
    eof_out = subprocess.run(
        [bash, "-s"],
        input=tm.indexed_remote_script(eof_plan, producer_catalog_rel=".producer-catalog"),
        capture_output=True, text=True, env={**os.environ, "HOME": str(home_eof)}, check=True,
    ).stdout
    eof_parsed = tm.parse_indexed_output(eof_out)
    assert [d.sid for d in eof_parsed.discovered] == [SID] and eof_parsed.producer_sig != ""
