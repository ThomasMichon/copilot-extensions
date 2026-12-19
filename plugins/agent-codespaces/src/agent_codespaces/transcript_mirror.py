"""Mirror a running CodeSpace session's transcript to this host as it grows.

A live session's history lives in its CodeSpace
(``~/.copilot/session-state/<id>/events.jsonl``); the host bridge keeps only an
in-memory tail, so after a host restart nothing on this machine could show what
came before. The Connection Owner already probes each running session every
couple of minutes. On that probe it also pulls the bytes appended since last
time to each transcript it mirrors (one short exec, by byte offset), and pushes
its mirror with agent-logger's ``session-sync push`` under its own label,
``.codespaces-live/<name>``, where the bridge's cold-store lookup (agent-logger
``session-fetch``) finds it. That namespace is the mirror's alone: the
close-out capture lands under ``.codespaces/<name>``, so neither ever replaces
or deletes the other's files (the lookup prefers the complete close-out copy),
and each push is an ordinary snapshot of a directory that only grows.

Only whole lines are mirrored, so a reader never sees a torn event; a line
longer than one read makes the next read larger. A remote transcript that
shrank (replaced) is mirrored again from its start.
"""

from __future__ import annotations

import base64
import logging
import re
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, cast

from remote_login_shell import wrap_login_shell

from ._ssh_retry import exec_with_retry
from .config import RUNTIME_DIR
from .transcript_index import (
    CONTINUITY_ANCHOR_BYTES,
    DEFAULT_DISCOVERY_INTERVAL_SECONDS,
    DEFAULT_DISCOVERY_PAGE_SIZE,
    DEFAULT_QUIET_VERIFY_BATCH_SIZE,
    DEFAULT_QUIET_VERIFY_INTERVAL_SECONDS,
    DEFAULT_RETIRE_AFTER_IDLE_POLLS,
    HEAD_ANCHOR_BYTES,
    FileIncarnation,
    MirrorCursor,
    ProbePlan,
    TranscriptIndexStore,
    VenueCatalog,
    compute_file_anchors,
)
from .transcript_protocol import (
    ACTIVE_MINUTES as ACTIVE_MINUTES,
    CHUNK_BYTES as CHUNK_BYTES,
    MAX_CHUNK_BYTES as MAX_CHUNK_BYTES,
    Chunk as Chunk,
    DiscoveredSession as DiscoveredSession,
    DiscoveryPageProgress as DiscoveryPageProgress,
    IndexedRemoteOutput as IndexedRemoteOutput,
    _DONE as _DONE,
    _HEAD as _HEAD,
    _INDEX_ENTRY as _INDEX_ENTRY,
    _META as _META,
    _MISSING as _MISSING,
    _PAGE as _PAGE,
    _PROD_SIG as _PROD_SIG,
    _ROOT_SIG as _ROOT_SIG,
    _SID as _SID,
    _UNCHANGED as _UNCHANGED,
    _WORKSPACE as _WORKSPACE,
    indexed_remote_script as indexed_remote_script,
    parse_indexed_output as parse_indexed_output,
    parse_output as parse_output,
    remote_script as remote_script,
)

log = logging.getLogger("agent-codespaces")

#: Where the host keeps each CodeSpace's mirror: ``<root>/<codespace>/session-state/<id>/``.
MIRROR_ROOT = RUNTIME_DIR / "transcripts"
#: The hub label group for live mirrors (close-out captures use ``.codespaces``).
LIVE_LABEL_GROUP = ".codespaces-live"

_CODESPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")

Opener = Callable[[str], Awaitable[Any]]
Pusher = Callable[[Path, str], "tuple[bool, str]"]


def landed_whole(output: str) -> bool:
    """Whether ``session-sync push`` output confirms the whole snapshot landed.
    It exits 0 for a disabled sync (``AGENT_LOGGER_SYNC_DISABLED``) and for a
    partial push that skipped locked files too; neither may clear the push debt."""
    return any(
        line.startswith("session-sync: ok ") and "locked file(s), will retry" not in line
        for line in (ln.strip() for ln in (output or "").splitlines())
    )


def push_complete(source: Path, label: str) -> tuple[bool, str]:
    """``session-sync push`` of the mirror: ``ok`` only when all of it landed."""
    from .sessions import _push_via_session_sync

    ok, detail = _push_via_session_sync(source, label, verbose=False)
    if ok and not landed_whole(detail):
        return False, f"push incomplete, retried next pass: {detail}"
    return ok, detail


class TranscriptMirror:
    """``await mirror(codespace)``: pull new transcript bytes, then push the mirror."""

    def __init__(
        self,
        *,
        open_manager: Opener | None = None,
        push: Pusher | None = None,
        root: Path | None = None,
        active_minutes: int = ACTIVE_MINUTES,
        chunk: int = CHUNK_BYTES,
        max_pending_bytes: int = MAX_CHUNK_BYTES,
        discovery_interval_seconds: float = DEFAULT_DISCOVERY_INTERVAL_SECONDS,
        discovery_page_size: int = DEFAULT_DISCOVERY_PAGE_SIZE,
        quiet_verify_interval_seconds: float = DEFAULT_QUIET_VERIFY_INTERVAL_SECONDS,
        quiet_verify_batch_size: int = DEFAULT_QUIET_VERIFY_BATCH_SIZE,
        retire_after_idle_polls: int = DEFAULT_RETIRE_AFTER_IDLE_POLLS,
        producer_catalog_rel: str | None = None,
        account: str = "",
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._open = open_manager
        self._push = push
        self._root = root or MIRROR_ROOT
        self._active = active_minutes
        self._chunk = chunk
        self._max_pending_bytes = max(1, int(max_pending_bytes))
        self._discovery_interval = float(discovery_interval_seconds)
        self._discovery_page_size = max(1, int(discovery_page_size))
        self._quiet_verify_interval = float(quiet_verify_interval_seconds)
        self._quiet_verify_batch_size = max(0, int(quiet_verify_batch_size))
        self._retire_after_idle_polls = max(0, int(retire_after_idle_polls))
        self._producer_catalog_rel = producer_catalog_rel
        self._account = account
        self._clock = clock or time.time
        self._limits: dict[tuple[str, str], int] = {}
        self._active_plans: dict[str, ProbePlan] = {}
        self._index = TranscriptIndexStore(self._root)

    @property
    def index_store(self) -> TranscriptIndexStore:
        return self._index

    def _session_dir(self, codespace: str, sid: str) -> Path:
        return self._root / codespace / "session-state" / sid

    def offsets(self, codespace: str) -> dict[str, int]:
        """Committed byte offsets for mirrored sessions.

        Uses the durable local catalog when present (zero directory enumeration
        of ``<codespace>/session-state``); falls back to scanning the local
        mirror directory only when no catalog exists yet.
        """
        if self._index.has_catalog(codespace):
            catalog, rebuilt = self._index.load_or_rebuild(codespace, account=self._account)
            if not rebuilt:
                return {
                    sid: cur.committed_offset
                    for sid, cur in catalog.entries.items()
                    if cur.mirrored and (cur.committed_offset > 0 or self._session_dir(codespace, sid).is_dir())
                }
        base = self._root / codespace / "session-state"
        if not base.is_dir():
            return {}
        return {
            d.name: (d / "events.jsonl").stat().st_size
            for d in base.iterdir()
            if _SID.match(d.name) and (d / "events.jsonl").is_file()
        }

    def limits(self, codespace: str) -> dict[str, int]:
        return {sid: n for (cs, sid), n in self._limits.items() if cs == codespace}

    def build_plan(
        self, codespace: str, *, force_discovery: bool = False,
    ) -> tuple[VenueCatalog, ProbePlan, int]:
        """Load/rebuild catalog, reconcile only selected local files, and build a bounded plan."""
        catalog, rebuilt = self._index.load_or_rebuild(codespace, account=self._account)
        expected_gen = catalog.catalog_generation
        plan, reconciled = self._index.select_probe_plan(
            codespace,
            catalog,
            now=self._clock(),
            chunk=self._chunk,
            limits=self.limits(codespace),
            discovery_interval_seconds=self._discovery_interval,
            discovery_page_size=self._discovery_page_size,
            quiet_verify_interval_seconds=self._quiet_verify_interval,
            quiet_verify_batch_size=self._quiet_verify_batch_size,
            force_discovery=force_discovery,
        )
        if rebuilt or reconciled:
            if self._index.save_fenced(catalog, expected_generation=expected_gen):
                expected_gen = catalog.catalog_generation
        return catalog, plan, expected_gen

    def apply(
        self, codespace: str, text: str, *, on_write_start: Callable[[], None] | None = None,
    ) -> dict[str, list[str]]:
        """Append the whole lines of each chunk.

        Returns the files written, per session (``events.jsonl`` and, on first
        sight, ``workspace.yaml``); the mirror is pushed only when some were.
        """
        catalog, _rebuilt = self._index.load_or_rebuild(codespace, account=self._account)
        expected_gen = catalog.catalog_generation
        parsed = parse_indexed_output(text)
        changed, _over_limit, should_save = self._apply_parsed(
            codespace,
            catalog,
            parsed,
            plan=None,
            now=self._clock(),
            on_write_start=on_write_start,
            require_complete=False,
        )
        if should_save:
            self._index.save_fenced(catalog, expected_generation=expected_gen)
        return changed

    def _apply_parsed(
        self,
        codespace: str,
        catalog: VenueCatalog,
        parsed: IndexedRemoteOutput,
        *,
        plan: ProbePlan | None,
        now: float,
        on_write_start: Callable[[], None] | None,
        require_complete: bool,
    ) -> tuple[dict[str, list[str]], list[str], bool]:
        """Apply parsed output to local mirror + in-memory catalog.

        Returns ``(changed_files, over_limit_sids, should_save_catalog)``.
        """
        if require_complete and not parsed.complete:
            return {}, [], False

        changed: dict[str, list[str]] = {}
        changed_sids: set[str] = set()
        over_limit: list[str] = []
        catalog_touched = False

        if parsed.root_sig:
            if catalog.root_sig and parsed.root_sig != catalog.root_sig:
                catalog.source_generation += 1
            if parsed.root_sig != catalog.root_sig:
                catalog.root_sig = parsed.root_sig
                catalog_touched = True
        if parsed.producer_sig and parsed.producer_sig != catalog.producer_catalog_sig:
            catalog.producer_catalog_sig = parsed.producer_sig
            catalog_touched = True

        for sid, inc in parsed.unchanged_updates.items():
            cur = catalog.entries.get(sid)
            if cur is not None:
                cur.remote = inc
                cur.last_verified_at = now
                catalog_touched = True

        for sid, off, size, reset, data in parsed.chunks:
            cur = catalog.entries.get(sid)
            if cur is None:
                cur = MirrorCursor(sid=sid, mirrored=True, state="active")
            path = self._session_dir(codespace, sid) / "events.jsonl"
            have = path.stat().st_size if path.is_file() else 0
            pending = self._index.read_pending(codespace, sid) if cur.pending_bytes > 0 else b""
            if len(pending) != cur.pending_bytes:
                pending = b""
                cur.pending_bytes = 0
                cur.read_offset = have + cur.remote_base_offset

            prev_tail = b""
            if cur.continuity_anchor_b64:
                try:
                    prev_tail = base64.b64decode(cur.continuity_anchor_b64)
                except ValueError:
                    prev_tail = b""

            expected_base = have + cur.remote_base_offset
            if reset:
                pending = b""
                prev_tail = b""
                self._index.clear_pending(codespace, sid)
                cur.remote_base_offset = 0
                cur.pending_bytes = 0
                cur.pending_over_limit = False
                cur.head_anchor_b64 = ""
                expected_base = 0
            elif cur.pending_over_limit and off == cur.read_offset:
                pass  # resumable overflow scan toward the over-limit line terminator
            elif off == expected_base:
                if pending:
                    pending = b""
                    self._index.clear_pending(codespace, sid)
                    cur.pending_bytes = 0
                    cur.pending_over_limit = False
            elif len(pending) > 0 and off == expected_base + len(pending):
                pass  # resumable continuation of buffered partial line
            else:
                continue  # stale offset (a concurrent pass moved it): next probe resumes

            key = (codespace, sid)
            # Zero-byte truncation reset: explicitly truncate local mirror and reset cursor.
            if reset and size == 0 and len(data) == 0:
                if path.is_file() or cur.committed_offset > 0:
                    if on_write_start is not None:
                        on_write_start()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"")
                    changed.setdefault(sid, []).append("events.jsonl")
                    changed_sids.add(sid)
                st = path.stat() if path.is_file() else None
                cur.committed_offset = 0
                cur.read_offset = 0
                cur.remote_base_offset = 0
                cur.pending_bytes = 0
                cur.pending_over_limit = False
                cur.local_size = 0
                cur.local_ino = st.st_ino if st is not None else None
                cur.local_mtime_ns = st.st_mtime_ns if st is not None else None
                cur.continuity_anchor_offset = 0
                cur.continuity_anchor_b64 = ""
                cur.head_anchor_b64 = ""
                cur.mirrored = True
                cur.state = "active"
                cur.idle_polls = 0
                cur.last_verified_at = now
                cur.remote = parsed.metadata.get(sid, FileIncarnation(size=0))
                self._limits.pop(key, None)
                catalog.entries[sid] = cur
                catalog_touched = True
                continue

            # Preserve the remote file's head anchor on byte 0 even if the first record
            # overflows max_pending_bytes and is not written to local events.jsonl.
            if not cur.head_anchor_b64 and off == 0 and data:
                cur.head_anchor_b64 = base64.b64encode(data[:HEAD_ANCHOR_BYTES]).decode("ascii")

            if cur.pending_over_limit:
                first_nl = data.find(b"\n")
                if first_nl < 0:
                    new_read = off + len(data)
                    tail_window = (prev_tail + data)[-CONTINUITY_ANCHOR_BYTES:]
                    cur.read_offset = new_read
                    cur.continuity_anchor_offset = max(0, new_read - len(tail_window))
                    cur.continuity_anchor_b64 = base64.b64encode(tail_window).decode("ascii")
                    cur.mirrored = True
                    cur.state = "active"
                    cur.idle_polls = 0
                    cur.last_verified_at = now
                    if sid in parsed.metadata:
                        cur.remote = parsed.metadata[sid]
                    else:
                        cur.remote.size = max(size, cur.read_offset)
                    over_limit.append(sid)
                    catalog.entries[sid] = cur
                    catalog_touched = True
                    continue

                # Over-limit record reached its newline terminator: clear overflow mode,
                # record the skipped byte shift explicitly, and resume on following bytes.
                skipped_until = off + first_nl + 1
                cur.remote_base_offset = max(0, skipped_until - have)
                cur.pending_over_limit = False
                cur.pending_bytes = 0
                self._index.write_pending(codespace, sid, b"")
                over_limit.append(sid)
                log.warning(
                    "transcript mirror for %s/%s: over-limit record terminated at remote byte %d; "
                    "resuming normal whole-line mirroring",
                    codespace,
                    sid,
                    skipped_until,
                )
                prev_tail = (prev_tail + data[: first_nl + 1])[-CONTINUITY_ANCHOR_BYTES:]
                data = data[first_nl + 1 :]
                off = skipped_until
                pending = b""
                if not data:
                    cur.read_offset = skipped_until
                    cur.continuity_anchor_offset = max(0, skipped_until - len(prev_tail))
                    cur.continuity_anchor_b64 = base64.b64encode(prev_tail).decode("ascii")
                    cur.mirrored = True
                    cur.state = "active"
                    cur.idle_polls = 0
                    cur.last_verified_at = now
                    if sid in parsed.metadata:
                        cur.remote = parsed.metadata[sid]
                    else:
                        cur.remote.size = max(size, cur.read_offset)
                    catalog.entries[sid] = cur
                    catalog_touched = True
                    continue

            combined = pending + data
            end = combined.rfind(b"\n")
            if end < 0:
                # No whole line yet. If this was a replacement of an already-mirrored file,
                # truncate old incarnation bytes immediately so they are never mixed.
                if reset and path.is_file() and have > 0:
                    if on_write_start is not None:
                        on_write_start()
                    path.write_bytes(b"")
                    changed.setdefault(sid, []).append("events.jsonl")
                    changed_sids.add(sid)
                    st = path.stat()
                    have = 0
                    cur.committed_offset = 0
                    cur.local_size = 0
                    cur.local_ino = st.st_ino
                    cur.local_mtime_ns = st.st_mtime_ns

                if len(combined) > self._max_pending_bytes:
                    # Enter resumable overflow scan without growing pending disk past cap.
                    new_read = off + len(data)
                    tail_window = (prev_tail + data)[-CONTINUITY_ANCHOR_BYTES:]
                    self._index.write_pending(codespace, sid, b"")
                    cur.pending_bytes = 0
                    cur.pending_over_limit = True
                    cur.read_offset = new_read
                    cur.continuity_anchor_offset = max(0, new_read - len(tail_window))
                    cur.continuity_anchor_b64 = base64.b64encode(tail_window).decode("ascii")
                    cur.mirrored = True
                    cur.state = "active"
                    cur.idle_polls = 0
                    cur.last_verified_at = now
                    if sid in parsed.metadata:
                        cur.remote = parsed.metadata[sid]
                    else:
                        cur.remote.size = max(size, cur.read_offset)
                    over_limit.append(sid)
                    log.warning(
                        "transcript mirror for %s/%s: partial line exceeds pending cap (%d > %d bytes); "
                        "scanning resumably to line terminator",
                        codespace,
                        sid,
                        len(combined),
                        self._max_pending_bytes,
                    )
                    catalog.entries[sid] = cur
                    catalog_touched = True
                    continue

                if combined:
                    self._index.write_pending(codespace, sid, combined)
                    cur.pending_bytes = len(combined)
                    cur.pending_over_limit = False
                    cur.read_offset = have + cur.remote_base_offset + len(combined)
                    if cur.remote_base_offset > 0:
                        tail_window = (prev_tail + data)[-CONTINUITY_ANCHOR_BYTES:]
                        cur.continuity_anchor_offset = max(0, cur.read_offset - len(tail_window))
                        cur.continuity_anchor_b64 = base64.b64encode(tail_window).decode("ascii")
                    else:
                        anc_off, anc_b64, head_b64 = compute_file_anchors(path, pending_bytes=combined)
                        cur.continuity_anchor_offset = anc_off
                        cur.continuity_anchor_b64 = anc_b64
                        cur.head_anchor_b64 = head_b64
                    cur.mirrored = True
                    cur.state = "active"
                    cur.idle_polls = 0
                    cur.last_verified_at = now
                    if sid in parsed.metadata:
                        cur.remote = parsed.metadata[sid]
                    else:
                        cur.remote.size = max(size, cur.read_offset)
                    if sid in parsed.workspaces and not path.parent.is_dir():
                        self._index.save_pending_workspace(codespace, sid, parsed.workspaces[sid])
                    catalog.entries[sid] = cur
                    catalog_touched = True

                # Maintain chunk-doubling limit for legacy callers using remote_script + limits().
                limit = self._limits.get(key, self._chunk)
                if len(data) >= limit and limit < MAX_CHUNK_BYTES:
                    self._limits[key] = min(limit * 2, MAX_CHUNK_BYTES)
                continue

            whole = combined[: end + 1]
            tail = combined[end + 1 :]
            if on_write_start is not None:
                on_write_start()
            path.parent.mkdir(parents=True, exist_ok=True)
            mode = "wb" if (reset or (off == 0 and len(pending) == 0 and cur.remote_base_offset == 0)) else "ab"
            with open(path, mode) as fh:
                fh.write(whole)
            st = path.stat()
            cur.committed_offset = st.st_size
            cur.local_size = st.st_size
            cur.local_ino = st.st_ino
            cur.local_mtime_ns = st.st_mtime_ns

            if len(tail) > self._max_pending_bytes:
                self._index.write_pending(codespace, sid, b"")
                cur.pending_bytes = 0
                cur.pending_over_limit = True
                cur.read_offset = st.st_size + cur.remote_base_offset + len(tail)
                over_limit.append(sid)
                tail_for_anchor = tail
                log.warning(
                    "transcript mirror for %s/%s: trailing partial line exceeds pending cap (%d > %d bytes); "
                    "scanning resumably to line terminator",
                    codespace,
                    sid,
                    len(tail),
                    self._max_pending_bytes,
                )
            elif tail:
                self._index.write_pending(codespace, sid, tail)
                cur.pending_bytes = len(tail)
                cur.pending_over_limit = False
                cur.read_offset = st.st_size + cur.remote_base_offset + len(tail)
                tail_for_anchor = tail
            else:
                self._index.write_pending(codespace, sid, b"")
                cur.pending_bytes = 0
                cur.pending_over_limit = False
                cur.read_offset = st.st_size + cur.remote_base_offset
                tail_for_anchor = b""

            if cur.remote_base_offset > 0:
                tail_window = (prev_tail + data)[-CONTINUITY_ANCHOR_BYTES:]
                cur.continuity_anchor_offset = max(0, cur.read_offset - len(tail_window))
                cur.continuity_anchor_b64 = base64.b64encode(tail_window).decode("ascii")
            else:
                anc_off, anc_b64, head_b64 = compute_file_anchors(path, pending_bytes=tail_for_anchor)
                cur.continuity_anchor_offset = anc_off
                cur.continuity_anchor_b64 = anc_b64
                cur.head_anchor_b64 = head_b64
            if sid in parsed.metadata:
                cur.remote = parsed.metadata[sid]
            else:
                cur.remote.size = max(size, cur.read_offset)
            cur.mirrored = True
            cur.state = "active"
            cur.idle_polls = 0
            cur.last_verified_at = now
            self._limits.pop(key, None)
            changed.setdefault(sid, []).append("events.jsonl")
            changed_sids.add(sid)

            if sid not in parsed.workspaces:
                cached_ws = self._index.take_pending_workspace(codespace, sid)
                if cached_ws is not None:
                    ws = self._session_dir(codespace, sid) / "workspace.yaml"
                    ws.write_bytes(cached_ws)
                    cur.workspace_mirrored = True
                    changed.setdefault(sid, []).append("workspace.yaml")

            catalog.entries[sid] = cur
            catalog_touched = True

        for sid, content in parsed.workspaces.items():
            ws = self._session_dir(codespace, sid) / "workspace.yaml"
            if ws.parent.is_dir():
                if on_write_start is not None:
                    on_write_start()
                ws.write_bytes(content)
                self._index.pending_workspace_path(codespace, sid).unlink(missing_ok=True)
                changed.setdefault(sid, []).append("workspace.yaml")
                changed_sids.add(sid)
                if sid in catalog.entries:
                    catalog.entries[sid].workspace_mirrored = True
                    catalog_touched = True

        for sid in parsed.missing_sids:
            cur = catalog.entries.get(sid)
            if cur is not None and cur.pending_bytes == 0 and not cur.pending_over_limit:
                cur.state = "quiet"
                cur.last_verified_at = now
                catalog_touched = True

        active_window_sec = max(0, int(self._active)) * 60
        if catalog.discovery_watermark_epoch <= 0 and now > 0:
            catalog.discovery_watermark_epoch = max(1, int(now) - active_window_sec)
            catalog_touched = True
        for disc in parsed.discovered:
            existing = catalog.entries.get(disc.sid)
            eligible_active = (
                disc.mtime_epoch > 0
                and (
                    (now - disc.mtime_epoch) < active_window_sec
                    or (
                        catalog.discovery_watermark_epoch > 0
                        and disc.mtime_epoch >= catalog.discovery_watermark_epoch
                    )
                )
            )
            if existing is None:
                # Leave remote incarnation unset for newly discovered active sessions
                # until their initial chunk transfers, so the next probe never treats
                # them as unchanged quiet history.
                catalog.entries[disc.sid] = MirrorCursor(
                    sid=disc.sid,
                    remote=FileIncarnation() if eligible_active else disc.incarnation,
                    committed_offset=0,
                    read_offset=0,
                    mirrored=False,
                    state="active" if eligible_active else "quiet",
                    idle_polls=0,
                    discovery_generation=catalog.source_generation + 1,
                    last_verified_at=now,
                )
                catalog_touched = True
            else:
                if existing.state == "quiet" and (
                    existing.remote.dev != disc.incarnation.dev
                    or existing.remote.ino != disc.incarnation.ino
                    or existing.remote.size != disc.incarnation.size
                    or existing.remote.mtime != disc.incarnation.mtime
                    or existing.remote.ctime != disc.incarnation.ctime
                ):
                    existing.state = "active"
                    existing.idle_polls = 0
                    catalog_touched = True
                elif existing.state == "quiet":
                    existing.last_verified_at = now
                    catalog_touched = True

        # Advance discovery / quiet cursors only on clean, complete responses.
        # Record the planning timestamp (not post-SSH completion time) so elapsed
        # read duration never delays the next scheduled cadence tick.
        schedule_ts = plan.planned_at if (plan is not None and plan.planned_at > 0.0) else now
        if parsed.complete and parsed.malformed_count == 0:
            if parsed.page_progress is not None:
                catalog.discovery_after_sid = (
                    "" if parsed.page_progress.wrapped else parsed.page_progress.next_after_sid
                )
                catalog.discovery_total = parsed.page_progress.total
                catalog.last_discovery_at = schedule_ts
                catalog.initialized = True
                catalog_touched = True
            elif plan is not None and plan.discover_page and parsed.producer_sig:
                catalog.last_discovery_at = schedule_ts
                catalog.initialized = True
                catalog_touched = True
            elif plan is not None and plan.cold_init:
                catalog.last_discovery_at = schedule_ts
                catalog.initialized = True
                catalog_touched = True

            if plan is not None and plan.quiet_batch_sids:
                catalog.quiet_cursor_sid = plan.quiet_batch_sids[-1]
                catalog.last_quiet_verify_at = schedule_ts
                for qsid in plan.quiet_batch_sids:
                    qcur = catalog.entries.get(qsid)
                    if qcur is not None:
                        qcur.last_verified_at = now
                catalog_touched = True
            elif catalog.initialized and catalog.last_quiet_verify_at <= 0.0:
                catalog.last_quiet_verify_at = schedule_ts
                catalog_touched = True

        # Retire idle active sessions to quiet ring only when no pending bytes/backlog/debt exist.
        # Record last_verified_at / idle_polls in memory without forcing a full catalog rewrite on
        # unchanged active polls; persist only when durable state (such as retirement) changes.
        if plan is not None and parsed.complete:
            has_debt = (self._root / f"{codespace}.dirty").exists()
            for target in plan.targets:
                if not target.is_active or target.sid in changed_sids:
                    continue
                cur = catalog.entries.get(target.sid)
                if cur is None:
                    continue
                cur.last_verified_at = now
                if cur.pending_bytes > 0 or cur.pending_over_limit:
                    continue
                if cur.remote.size > cur.read_offset:
                    continue
                cur.idle_polls += 1
                if (
                    self._retire_after_idle_polls > 0
                    and cur.idle_polls >= self._retire_after_idle_polls
                    and not has_debt
                ):
                    cur.state = "quiet"
                    catalog_touched = True

        return changed, over_limit, catalog_touched

    def owed_codespaces(self) -> list[str]:
        """CodeSpaces with a mirror push, or a deleted one's prune, still owed."""
        if not self._root.is_dir():
            return []
        return sorted({
            p.stem for pattern in ("*.dirty", "*.prune") for p in self._root.glob(pattern)
            if p.is_file() and _CODESPACE.match(p.stem)
        })

    async def push_owed(self, codespace: str) -> dict[str, Any]:
        """Push an already-dirty mirror without contacting the CodeSpace, then
        prune it if its CodeSpace was deleted meanwhile and nothing is owed."""
        if not _CODESPACE.match(codespace or ""):
            return {"ok": False, "detail": "not a CodeSpace name"}
        result = await self._push_dirty(codespace)
        if (self._root / f"{codespace}.prune").exists():
            from .owner_beacon import owner_native_call

            await owner_native_call(self.prune_if_clean, codespace)
        return result

    def _reconcile_owed_snapshot(
        self, codespace: str, catalog: VenueCatalog | None = None,
    ) -> tuple[VenueCatalog | None, bool]:
        """Normalize every local ``events.jsonl`` in an owed (``.dirty``) mirror before publishing.

        Runs only when pre-existing push debt is present (for example after a crash
        leaving a torn trailing record in an unselected or unindexed session); clean
        steady-state passes never enumerate ``<codespace>/session-state``.
        """
        base = self._root / codespace / "session-state"
        if not base.is_dir():
            return catalog, False
        rebuilt = False
        if catalog is None:
            catalog, rebuilt = self._index.load_or_rebuild(codespace, account=self._account)
        reconciled = rebuilt
        for child in base.iterdir():
            if not _SID.match(child.name):
                continue
            events = child / "events.jsonl"
            if not events.is_file():
                continue
            cur = catalog.entries.get(child.name)
            if cur is None:
                cur = MirrorCursor(
                    sid=child.name,
                    mirrored=False,
                    workspace_mirrored=(child / "workspace.yaml").is_file(),
                    state="active",
                )
                catalog.entries[child.name] = cur
                reconciled = True
            if not self._index.validate_local_cursor(codespace, cur):
                reconciled = True
        return catalog, reconciled

    async def _push_dirty(self, codespace: str) -> dict[str, Any]:
        dirty = self._root / f"{codespace}.dirty"
        if not dirty.exists():
            return {"ok": True, "changed": 0}
        from single_instance_lease import AlreadyRunningError, SingleInstance

        lease = SingleInstance(self._root, service="transcript-mirror", lock_name=f"{codespace}.lock")
        try:
            lease.acquire()
        except AlreadyRunningError:
            return {"ok": True, "changed": 0, "detail": "another pass is mirroring this CodeSpace"}
        handed_off = False
        try:
            def push_only() -> dict[str, Any]:
                try:
                    return self._append_and_push(codespace, None)
                finally:
                    lease.release()

            handed_off = True
            from .owner_beacon import owner_native_call

            return cast(dict[str, Any], await owner_native_call(push_only))
        finally:
            if not handed_off:
                lease.release()

    def request_prune(self, codespace: str) -> bool:
        """A deleted CodeSpace's mirror goes once no push is owed: now, or (a
        persisted ``<codespace>.prune`` request) by a later owed-push pass."""
        if not _CODESPACE.match(codespace or "") or not self._root.is_dir():
            return False
        # A first pass holds ``<codespace>.lock`` before its ``<codespace>/`` exists.
        if (
            not (self._root / codespace).exists()
            and not (self._root / f"{codespace}.lock").exists()
            and not self._index.index_dir(codespace).exists()
        ):
            return False
        (self._root / f"{codespace}.prune").touch()
        return self.prune_if_clean(codespace)

    def prune_if_clean(self, codespace: str) -> bool:
        """Remove a deleted CodeSpace's local mirror and index only when no push is owed."""
        if not _CODESPACE.match(codespace or "") or not self._root.is_dir():
            return False
        dirty = self._root / f"{codespace}.dirty"
        request = self._root / f"{codespace}.prune"
        if dirty.exists():
            return False
        target = self._root / codespace
        lock_file = self._root / f"{codespace}.lock"
        index_dir = self._index.index_dir(codespace)
        if not target.exists() and not lock_file.exists() and not index_dir.exists():
            request.unlink(missing_ok=True)
            return False
        from single_instance_lease import AlreadyRunningError, SingleInstance

        lease = SingleInstance(self._root, service="transcript-mirror", lock_name=f"{codespace}.lock")
        try:
            lease.acquire()
        except AlreadyRunningError:
            return False
        try:
            if dirty.exists():
                return False
            if target.exists():
                shutil.rmtree(target)
            self._index.remove_index(codespace)
            request.unlink(missing_ok=True)
            return True
        finally:
            # The (empty) lock file stays: unlinking it after the release would
            # let a waiter lock the old inode while a later pass locks a new one.
            lease.release()

    async def __call__(self, codespace: str) -> dict[str, Any]:
        """One pass: read what's new on the box, append it here, push the mirror.

        The whole pass holds an OS lock on ``<root>/<codespace>.lock``, so two
        Owners (a replacement starting while an old one shuts down) never mirror
        the same CodeSpace at once; a pass that finds it held skips. Once the
        append-and-push runs in its worker thread, that thread owns the lock and
        releases it when it finishes. Cancellation waits for that native outcome
        before releasing the Owner's mirror slot; it never replays an unknown push.
        """
        if not _CODESPACE.match(codespace or ""):
            return {"ok": False, "detail": "not a CodeSpace name"}
        from single_instance_lease import AlreadyRunningError, SingleInstance

        lease = SingleInstance(self._root, service="transcript-mirror", lock_name=f"{codespace}.lock")
        try:
            lease.acquire()
        except AlreadyRunningError:
            return {"ok": True, "changed": 0, "detail": "another pass is mirroring this CodeSpace"}
        handed_off = False
        try:
            from .owner_beacon import owner_native_call

            catalog, plan, expected_gen = cast(
                tuple[VenueCatalog, ProbePlan, int],
                await owner_native_call(self.build_plan, codespace),
            )
            self._active_plans[codespace] = plan
            try:
                stdout = await self._read(codespace)
            except Exception as exc:  # the box unreachable: a push still owed goes ahead
                log.debug("transcript mirror: read on %s failed: %s", codespace, exc)
                stdout = None
            finally:
                self._active_plans.pop(codespace, None)
            if stdout is None and not (self._root / f"{codespace}.dirty").exists():
                return {"ok": False, "detail": "read failed"}

            def append_and_push() -> dict[str, Any]:
                try:
                    return self._append_and_push(
                        codespace,
                        stdout,
                        catalog=catalog,
                        plan=plan,
                        expected_gen=expected_gen,
                    )
                finally:
                    lease.release()

            handed_off = True
            return cast(dict[str, Any], await owner_native_call(append_and_push))
        finally:
            if not handed_off:
                lease.release()

    async def _read(self, codespace: str) -> str | None:
        """What the box has beyond this mirror (the script's output), or None."""
        opener = self._open
        if opener is None:
            from .session_forwards import _open_codespace

            opener = _open_codespace
        plan = self._active_plans.get(codespace)
        if plan is None:
            _, plan, _ = self.build_plan(codespace)
        manager = None
        try:
            manager = await opener(codespace)
            script = indexed_remote_script(
                plan,
                active_minutes=self._active,
                chunk=self._chunk,
                producer_catalog_rel=self._producer_catalog_rel,
            )
            result = await exec_with_retry(
                manager, codespace, wrap_login_shell(script), timeout=60.0, attempts=2,
            )
            if getattr(result, "exit_code", None) != 0:
                log.debug("transcript mirror: read on %s exited %s", codespace,
                          getattr(result, "exit_code", None))
                return None
            return getattr(result, "stdout", "") or ""
        finally:
            if manager is not None:
                try:
                    await manager.disconnect(codespace)
                except Exception as exc:
                    log.debug("transcript mirror: disconnect from %s failed: %s", codespace, exc)

    def _append_and_push(
        self,
        codespace: str,
        stdout: str | None,
        *,
        catalog: VenueCatalog | None = None,
        plan: ProbePlan | None = None,
        expected_gen: int | None = None,
    ) -> dict[str, Any]:
        # Marked before any whole event line is appended, cleared only once a push succeeds:
        # the appended bytes won't be read again, so a failed or interrupted
        # push is retried by the next pass (after a restart too) until it lands.
        dirty = self._root / f"{codespace}.dirty"
        preexisting_dirty = dirty.exists()

        def mark_dirty() -> None:
            dirty.parent.mkdir(parents=True, exist_ok=True)
            dirty.touch()

        changed: dict[str, list[str]] = {}
        over_limit: list[str] = []
        if preexisting_dirty and (self._root / codespace / "session-state").is_dir():
            if catalog is None or expected_gen is None:
                catalog, _rb = self._index.load_or_rebuild(codespace, account=self._account)
                expected_gen = catalog.catalog_generation
            catalog, owed_reconciled = self._reconcile_owed_snapshot(codespace, catalog)
            if owed_reconciled and catalog is not None and expected_gen is not None:
                if not self._index.save_fenced(catalog, expected_generation=expected_gen):
                    return {"ok": False, "changed": 0, "detail": "catalog generation conflict"}
                expected_gen = catalog.catalog_generation
        if stdout is not None:
            parsed = parse_indexed_output(stdout)
            if not parsed.complete:
                log.warning(
                    "transcript mirror for %s: incomplete remote response (missing %s); "
                    "preserving last confirmed cursor and debt",
                    codespace,
                    _DONE,
                )
                return {"ok": False, "changed": 0, "detail": "incomplete remote response"}
            if parsed.malformed_count > 0:
                log.warning(
                    "transcript mirror for %s: malformed remote response (%d invalid record(s)); "
                    "preserving last confirmed cursor and debt",
                    codespace,
                    parsed.malformed_count,
                )
                return {
                    "ok": False,
                    "changed": 0,
                    "detail": f"malformed remote response ({parsed.malformed_count} invalid record(s))",
                }
            if catalog is None or expected_gen is None:
                catalog, _rebuilt = self._index.load_or_rebuild(codespace, account=self._account)
                expected_gen = catalog.catalog_generation
            changed, over_limit, should_save = self._apply_parsed(
                codespace,
                catalog,
                parsed,
                plan=plan,
                now=self._clock(),
                on_write_start=mark_dirty,
                require_complete=True,
            )
            if should_save:
                if not self._index.save_fenced(catalog, expected_generation=expected_gen):
                    return {"ok": False, "changed": len(changed), "detail": "catalog generation conflict"}

        if not changed and not dirty.exists():
            res: dict[str, Any] = {"ok": True, "changed": 0}
            if over_limit:
                res["over_limit"] = over_limit
            return res
        if not changed and not (self._root / codespace).is_dir():
            dirty.unlink(missing_ok=True)  # nothing here to push: a debt that could never settle
            res = {"ok": True, "changed": 0}
            if over_limit:
                res["over_limit"] = over_limit
            return res
        push = self._push or push_complete
        ok, detail = push(self._root / codespace, f"{LIVE_LABEL_GROUP}/{codespace}")
        if ok:
            dirty.unlink(missing_ok=True)
        else:
            log.warning("transcript mirror for %s: push failed (retried next pass): %s", codespace, detail)
        res = {"ok": ok, "changed": len(changed), "detail": detail}
        if over_limit:
            res["over_limit"] = over_limit
        return res
