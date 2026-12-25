"""Durable local catalog, append cursors, and pending-tail storage for transcript mirroring.

State lives under ``<mirror_root>/.index/<codespace>/`` -- strictly outside the
pushed ``<mirror_root>/<codespace>/`` directory -- so index metadata and
unfinished partial-line buffers are never uploaded as transcript content by
``session-sync push``.

Bounded catch-up latency contract
---------------------------------
For a venue with up to ``SUPPORTED_CATALOG_SIZE`` (10,000) sessions:

* Active/backlogged sessions are probed directly on every poll in ``O(active)``
  metadata work, with zero directory listing and zero local-history enumeration.
* New-session compatibility discovery scans one resumable page of
  ``discovery_page_size`` (default ``B = 250``) entries whenever discovery is
  due (default every ``120s``) or when the remote root directory signature
  changes, completing a full sweep in at most
  ``ceil(N / B) * discovery_interval_seconds`` (80 minutes at defaults for
  10,000 entries; 1 poll when ``N <= B`` or when a producer catalog signal is
  present).
* Quiet historical sessions are verified in a rotating ring of
  ``quiet_verify_batch_size`` (default ``Q = 30``) entries whenever quiet
  verification is due (default every ``120s``), with a reserved wire budget
  independent of active sessions, guaranteeing bounded catch-up for historical
  sessions that append again within
  ``ceil(N / Q) * quiet_verify_interval_seconds``.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import os
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("agent-codespaces")

CATALOG_SCHEMA_VERSION = 1
INDEX_DIR_NAME = ".index"
CATALOG_FILENAME = "catalog.json"
PENDING_DIR_NAME = "pending"

#: Tail continuity anchor size (bytes ending at ``read_offset``) verified before append.
CONTINUITY_ANCHOR_BYTES = 64
#: Head anchor size (bytes from offset 0) checked on same-size timestamp changes.
HEAD_ANCHOR_BYTES = 32

#: Supported catalog scale used to compute published catch-up bounds.
SUPPORTED_CATALOG_SIZE = 10_000
#: Default compatibility discovery page size (B).
DEFAULT_DISCOVERY_PAGE_SIZE = 250
#: Default interval (seconds) between due compatibility discovery pages.
DEFAULT_DISCOVERY_INTERVAL_SECONDS = 120.0
#: Default rotating quiet-session verification batch size (Q).
DEFAULT_QUIET_VERIFY_BATCH_SIZE = 30
#: Default interval (seconds) between due quiet-session verification batches.
DEFAULT_QUIET_VERIFY_INTERVAL_SECONDS = 120.0
#: Consecutive unchanged polls before an idle active session (with no pending bytes
#: or debt) retires to the quiet verification ring.
DEFAULT_RETIRE_AFTER_IDLE_POLLS = 3
#: Maximum active targets embedded into a single remote probe invocation so
#: command-line size stays well below POSIX/Windows argv limits even after a
#: large catalog rebuild.
MAX_ACTIVE_TARGETS_PER_PROBE = 25
#: Separate wire-byte budgets for active and quiet target rows so active load
#: never starves guaranteed quiet-verification throughput while the full wrapped
#: SSH command stays safely under Windows's 32,767-character CreateProcess limit.
MAX_ACTIVE_PAYLOAD_BYTES = 8_000
MAX_QUIET_PAYLOAD_BYTES = 10_000

_SID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{7,63}$")
_CODESPACE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_SAFE_FIELD = re.compile(r"^[^\r\n|\x00]*$")
_SAFE_SIG = re.compile(r"^[^\r\n\x00]*$")
_SAFE_REL_FILE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def max_discovery_cycle_seconds(
    catalog_size: int = SUPPORTED_CATALOG_SIZE,
    *,
    page_size: int = DEFAULT_DISCOVERY_PAGE_SIZE,
    interval_seconds: float = DEFAULT_DISCOVERY_INTERVAL_SECONDS,
) -> float:
    """Worst-case time (seconds) for one full compatibility discovery sweep."""
    if catalog_size <= 0 or page_size <= 0 or interval_seconds <= 0:
        return 0.0
    return math.ceil(catalog_size / page_size) * float(interval_seconds)


def max_quiet_verify_cycle_seconds(
    catalog_size: int = SUPPORTED_CATALOG_SIZE,
    *,
    batch_size: int = DEFAULT_QUIET_VERIFY_BATCH_SIZE,
    interval_seconds: float = DEFAULT_QUIET_VERIFY_INTERVAL_SECONDS,
) -> float:
    """Worst-case time (seconds) for one full rotating quiet-session sweep."""
    if catalog_size <= 0 or batch_size <= 0 or interval_seconds <= 0:
        return 0.0
    return math.ceil(catalog_size / batch_size) * float(interval_seconds)


def is_valid_sid(sid: str) -> bool:
    return bool(isinstance(sid, str) and _SID.match(sid))


def is_valid_safe_rel_file(name: str | None) -> bool:
    return bool(
        isinstance(name, str)
        and name not in (".", "..")
        and _SAFE_REL_FILE.match(name)
    )


def _sanitized_stamp(value: Any) -> str:
    if not isinstance(value, str) or not _SAFE_FIELD.match(value):
        return ""
    return value


def _sanitized_sig(value: Any) -> str:
    if not isinstance(value, str) or not _SAFE_SIG.match(value):
        return ""
    return value


def _optional_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return int(value)


def _trim_torn_trailing_line(events_path: Path) -> int:
    """Truncate any incomplete trailing line (no trailing ``\\n``) from ``events_path``.

    Returns the normalized byte length. Intact newline-terminated files return
    in O(1) after reading only the final byte.
    """
    if not events_path.is_file():
        return 0
    size = events_path.stat().st_size
    if size == 0:
        return 0
    with open(events_path, "r+b") as fh:
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return size
        pos = size
        cut = 0
        step = 65_536
        while pos > 0:
            read_start = max(0, pos - step)
            fh.seek(read_start)
            buf = fh.read(pos - read_start)
            nl = buf.rfind(b"\n")
            if nl >= 0:
                cut = read_start + nl + 1
                break
            pos = read_start
        fh.truncate(cut)
        fh.flush()
        return cut


def compute_file_anchors(
    events_path: Path,
    *,
    pending_bytes: bytes = b"",
) -> tuple[int, str, str]:
    """Compute ``(anchor_offset, tail_anchor_b64, head_anchor_b64)`` in O(1) I/O.

    Reads at most ``HEAD_ANCHOR_BYTES`` from the start and ``CONTINUITY_ANCHOR_BYTES``
    from the combined end of ``events.jsonl`` + ``pending_bytes``.
    """
    committed = events_path.stat().st_size if events_path.is_file() else 0
    total = committed + len(pending_bytes)
    if total == 0:
        return 0, "", ""

    head_raw = b""
    if committed > 0:
        with open(events_path, "rb") as fh:
            head_raw = fh.read(HEAD_ANCHOR_BYTES)
    if len(head_raw) < HEAD_ANCHOR_BYTES and pending_bytes:
        need = HEAD_ANCHOR_BYTES - len(head_raw)
        head_raw += pending_bytes[:need]

    anchor_offset = max(0, total - CONTINUITY_ANCHOR_BYTES)
    if len(pending_bytes) >= CONTINUITY_ANCHOR_BYTES:
        tail_raw = pending_bytes[-CONTINUITY_ANCHOR_BYTES:]
    else:
        need_from_file = CONTINUITY_ANCHOR_BYTES - len(pending_bytes)
        file_tail = b""
        if committed > 0 and need_from_file > 0:
            read_start = max(0, committed - need_from_file)
            with open(events_path, "rb") as fh:
                fh.seek(read_start)
                file_tail = fh.read(committed - read_start)
        tail_raw = file_tail + pending_bytes

    return (
        anchor_offset,
        base64.b64encode(tail_raw).decode("ascii"),
        base64.b64encode(head_raw).decode("ascii"),
    )


@dataclass
class FileIncarnation:
    """Remote file identity snapshot from GNU ``stat``."""

    dev: int | None = None
    ino: int | None = None
    size: int = 0
    mtime: str = ""
    ctime: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "dev": self.dev,
            "ino": self.ino,
            "size": self.size,
            "mtime": self.mtime,
            "ctime": self.ctime,
        }

    @classmethod
    def from_dict(cls, data: Any) -> FileIncarnation:
        if not isinstance(data, dict):
            return cls()
        return cls(
            dev=_optional_int(data.get("dev")),
            ino=_optional_int(data.get("ino")),
            size=_nonneg_int(data.get("size"), 0),
            mtime=_sanitized_stamp(data.get("mtime")),
            ctime=_sanitized_stamp(data.get("ctime")),
        )


@dataclass
class MirrorCursor:
    """Per-session incremental mirroring cursor stored in the local catalog."""

    sid: str
    remote: FileIncarnation = field(default_factory=FileIncarnation)
    committed_offset: int = 0
    read_offset: int = 0
    remote_base_offset: int = 0
    pending_bytes: int = 0
    pending_over_limit: bool = False
    continuity_anchor_offset: int = 0
    continuity_anchor_b64: str = ""
    head_anchor_b64: str = ""
    local_size: int = 0
    local_ino: int | None = None
    local_mtime_ns: int | None = None
    mirrored: bool = False
    workspace_mirrored: bool = False
    state: str = "active"
    idle_polls: int = 0
    discovery_generation: int = 0
    last_verified_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "sid": self.sid,
            "remote": self.remote.to_dict(),
            "committed_offset": self.committed_offset,
            "read_offset": self.read_offset,
            "remote_base_offset": self.remote_base_offset,
            "pending_bytes": self.pending_bytes,
            "pending_over_limit": self.pending_over_limit,
            "continuity_anchor_offset": self.continuity_anchor_offset,
            "continuity_anchor_b64": self.continuity_anchor_b64,
            "head_anchor_b64": self.head_anchor_b64,
            "local_size": self.local_size,
            "local_ino": self.local_ino,
            "local_mtime_ns": self.local_mtime_ns,
            "mirrored": self.mirrored,
            "workspace_mirrored": self.workspace_mirrored,
            "state": self.state,
            "idle_polls": self.idle_polls,
            "discovery_generation": self.discovery_generation,
            "last_verified_at": self.last_verified_at,
        }

    @classmethod
    def from_dict(cls, sid: str, data: Any) -> MirrorCursor | None:
        if not is_valid_sid(sid) or not isinstance(data, dict):
            return None
        state = data.get("state")
        if state not in ("active", "quiet"):
            state = "active"
        committed = _nonneg_int(data.get("committed_offset"), 0)
        remote_base = _nonneg_int(data.get("remote_base_offset"), 0)
        pending = _nonneg_int(data.get("pending_bytes"), 0)
        over_limit = bool(data.get("pending_over_limit", False))
        expected_min_read = committed + remote_base + pending
        read_off = _nonneg_int(data.get("read_offset"), expected_min_read)
        if not over_limit and read_off != expected_min_read:
            read_off = committed + remote_base
            pending = 0
        elif over_limit and read_off < committed + remote_base:
            read_off = committed + remote_base
            pending = 0
            over_limit = False
        last_verified = data.get("last_verified_at", 0.0)
        last_verified_f = (
            float(last_verified)
            if isinstance(last_verified, (int, float)) and not isinstance(last_verified, bool)
            else 0.0
        )
        return cls(
            sid=sid,
            remote=FileIncarnation.from_dict(data.get("remote")),
            committed_offset=committed,
            read_offset=read_off,
            remote_base_offset=remote_base,
            pending_bytes=pending,
            pending_over_limit=over_limit,
            continuity_anchor_offset=_nonneg_int(data.get("continuity_anchor_offset"), 0),
            continuity_anchor_b64=_sanitized_stamp(data.get("continuity_anchor_b64")),
            head_anchor_b64=_sanitized_stamp(data.get("head_anchor_b64")),
            local_size=_nonneg_int(data.get("local_size"), committed),
            local_ino=_optional_int(data.get("local_ino")),
            local_mtime_ns=_optional_int(data.get("local_mtime_ns")),
            mirrored=bool(data.get("mirrored", committed > 0)),
            workspace_mirrored=bool(data.get("workspace_mirrored", False)),
            state=state,
            idle_polls=_nonneg_int(data.get("idle_polls"), 0),
            discovery_generation=_nonneg_int(data.get("discovery_generation"), 0),
            last_verified_at=last_verified_f,
        )


@dataclass
class VenueCatalog:
    """Durable per-CodeSpace catalog of mirrored and quiet remote sessions."""

    codespace: str
    source_key: str
    schema_version: int = CATALOG_SCHEMA_VERSION
    account: str = ""
    remote_root: str = "~/.copilot/session-state"
    catalog_generation: int = 0
    source_generation: int = 0
    root_sig: str = ""
    producer_catalog_sig: str = ""
    discovery_after_sid: str = ""
    discovery_total: int = 0
    discovery_watermark_epoch: int = 0
    last_discovery_at: float = 0.0
    quiet_cursor_sid: str = ""
    last_quiet_verify_at: float = 0.0
    initialized: bool = False
    entries: dict[str, MirrorCursor] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "codespace": self.codespace,
            "source_key": self.source_key,
            "account": self.account,
            "remote_root": self.remote_root,
            "catalog_generation": self.catalog_generation,
            "source_generation": self.source_generation,
            "root_sig": self.root_sig,
            "producer_catalog_sig": self.producer_catalog_sig,
            "discovery_after_sid": self.discovery_after_sid,
            "discovery_total": self.discovery_total,
            "discovery_watermark_epoch": self.discovery_watermark_epoch,
            "last_discovery_at": self.last_discovery_at,
            "quiet_cursor_sid": self.quiet_cursor_sid,
            "last_quiet_verify_at": self.last_quiet_verify_at,
            "initialized": self.initialized,
            "entries": {sid: cur.to_dict() for sid, cur in self.entries.items()},
        }

    @classmethod
    def from_dict(
        cls,
        data: Any,
        *,
        expected_codespace: str,
        expected_source_key: str,
    ) -> VenueCatalog:
        if not isinstance(data, dict):
            raise ValueError("catalog root is not a JSON object")
        if data.get("schema_version") != CATALOG_SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {data.get('schema_version')!r}")
        if data.get("codespace") != expected_codespace:
            raise ValueError("codespace mismatch in catalog")
        if data.get("source_key") != expected_source_key:
            raise ValueError("source_key mismatch in catalog")
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, dict):
            raise ValueError("catalog entries must be a JSON object")
        entries: dict[str, MirrorCursor] = {}
        for sid, raw_cursor in raw_entries.items():
            if not isinstance(sid, str):
                raise ValueError("non-string session id in catalog")
            cursor = MirrorCursor.from_dict(sid, raw_cursor)
            if cursor is None:
                raise ValueError(f"invalid cursor entry for {sid!r}")
            entries[sid] = cursor
        disc_after = data.get("discovery_after_sid", "")
        quiet_cur = data.get("quiet_cursor_sid", "")
        last_disc = data.get("last_discovery_at", 0.0)
        last_quiet = data.get("last_quiet_verify_at", 0.0)
        return cls(
            schema_version=CATALOG_SCHEMA_VERSION,
            codespace=expected_codespace,
            source_key=expected_source_key,
            account=_sanitized_stamp(data.get("account", "")),
            remote_root=_sanitized_stamp(data.get("remote_root", "~/.copilot/session-state")),
            catalog_generation=_nonneg_int(data.get("catalog_generation"), 0),
            source_generation=_nonneg_int(data.get("source_generation"), 0),
            root_sig=_sanitized_sig(data.get("root_sig", "")),
            producer_catalog_sig=_sanitized_sig(data.get("producer_catalog_sig", "")),
            discovery_after_sid=disc_after if isinstance(disc_after, str) else "",
            discovery_total=_nonneg_int(data.get("discovery_total"), 0),
            discovery_watermark_epoch=_nonneg_int(data.get("discovery_watermark_epoch"), 0),
            last_discovery_at=float(last_disc) if isinstance(last_disc, (int, float)) else 0.0,
            quiet_cursor_sid=quiet_cur if isinstance(quiet_cur, str) else "",
            last_quiet_verify_at=float(last_quiet) if isinstance(last_quiet, (int, float)) else 0.0,
            initialized=bool(data.get("initialized", False)),
            entries=entries,
        )


@dataclass(frozen=True)
class RemoteProbeTarget:
    """Validated target record embedded into one remote probe invocation."""

    sid: str
    read_offset: int
    limit: int
    mirrored: bool
    dev: int | None
    ino: int | None
    size: int | None
    mtime: str
    ctime: str
    anchor_offset: int
    anchor_len: int
    anchor_b64: str
    head_len: int
    head_b64: str
    workspace_needed: bool
    is_active: bool


@dataclass(frozen=True)
class ProbePlan:
    """Bounded work plan for one remote transcript mirror pass."""

    targets: tuple[RemoteProbeTarget, ...]
    expected_root_sig: str
    expected_producer_sig: str
    discover_page: bool
    discovery_after_sid: str
    discovery_page_size: int
    quiet_batch_sids: tuple[str, ...]
    cold_init: bool
    planned_at: float = 0.0


class TranscriptIndexStore:
    """Manages durable catalog/cursor and pending-tail storage under ``<root>/.index/``."""

    def __init__(self, mirror_root: Path) -> None:
        self._root = mirror_root
        # In-memory cache keyed by (codespace, source_key) -> (mtime_ns, size, VenueCatalog)
        # so unchanged steady-state polls avoid re-parsing the full catalog from disk.
        self._cache: dict[tuple[str, str], tuple[int, int, VenueCatalog]] = {}

    def source_key(
        self,
        codespace: str,
        *,
        account: str = "",
        remote_root: str = "~/.copilot/session-state",
    ) -> str:
        """Stable scope key tying source root, account, venue, and remote root."""
        root_norm = os.path.normcase(os.path.abspath(str(self._root)))
        return f"v{CATALOG_SCHEMA_VERSION}|{root_norm}|{account}|{codespace}|{remote_root}"

    def index_dir(self, codespace: str) -> Path:
        if not _CODESPACE.match(codespace or ""):
            raise ValueError(f"invalid codespace name: {codespace!r}")
        return self._root / INDEX_DIR_NAME / codespace

    def catalog_path(self, codespace: str) -> Path:
        return self.index_dir(codespace) / CATALOG_FILENAME

    def pending_dir(self, codespace: str) -> Path:
        return self.index_dir(codespace) / PENDING_DIR_NAME

    def pending_path(self, codespace: str, sid: str) -> Path:
        if not is_valid_sid(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        return self.pending_dir(codespace) / f"{sid}.part"

    def pending_workspace_path(self, codespace: str, sid: str) -> Path:
        if not is_valid_sid(sid):
            raise ValueError(f"invalid session id: {sid!r}")
        return self.pending_dir(codespace) / f"{sid}.workspace.yaml"

    def _events_path(self, codespace: str, sid: str) -> Path:
        return self._root / codespace / "session-state" / sid / "events.jsonl"

    def _workspace_path(self, codespace: str, sid: str) -> Path:
        return self._root / codespace / "session-state" / sid / "workspace.yaml"

    def has_catalog(self, codespace: str) -> bool:
        if not _CODESPACE.match(codespace or ""):
            return False
        return self.catalog_path(codespace).is_file()

    def load_or_rebuild(
        self,
        codespace: str,
        *,
        account: str = "",
        remote_root: str = "~/.copilot/session-state",
    ) -> tuple[VenueCatalog, bool]:
        """Load the durable catalog without scanning history, or rebuild if missing/corrupt."""
        expected_key = self.source_key(codespace, account=account, remote_root=remote_root)
        path = self.catalog_path(codespace)
        cache_key = (codespace, expected_key)
        if path.is_file():
            try:
                st = path.stat()
                cached = self._cache.get(cache_key)
                if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
                    return cached[2], False
                raw = json.loads(path.read_text(encoding="utf-8"))
                cat = VenueCatalog.from_dict(
                    raw,
                    expected_codespace=codespace,
                    expected_source_key=expected_key,
                )
                self._cache[cache_key] = (st.st_mtime_ns, st.st_size, cat)
                return cat, False
            except Exception as exc:
                self._cache.pop(cache_key, None)
                log.warning(
                    "transcript index for %s unreadable (%s); rebuilding from local mirror",
                    codespace,
                    exc,
                )
        else:
            self._cache.pop(cache_key, None)
        prior_gen = self.current_generation(codespace)
        return (
            self.rebuild_from_mirror(
                codespace,
                account=account,
                remote_root=remote_root,
                prior_generation=prior_gen,
            ),
            True,
        )

    def rebuild_from_mirror(
        self, codespace: str, *, account: str = "",
        remote_root: str = "~/.copilot/session-state", prior_generation: int | None = None,
    ) -> VenueCatalog:
        """Bounded recovery rebuild from local mirror files without touching debt or mirror data."""
        expected_key = self.source_key(codespace, account=account, remote_root=remote_root)
        catalog = VenueCatalog(
            codespace=codespace, source_key=expected_key, account=account, remote_root=remote_root,
            catalog_generation=prior_generation if prior_generation is not None else 0,
            source_generation=1, initialized=False,
        )
        # Drop any unverified pending partial files left behind when catalog was lost/corrupt.
        pdir = self.pending_dir(codespace)
        if pdir.is_dir():
            shutil.rmtree(pdir, ignore_errors=True)

        base = self._root / codespace / "session-state"
        rebuilt_items: list[tuple[int, str, MirrorCursor]] = []
        if base.is_dir():
            for child in base.iterdir():
                if not is_valid_sid(child.name):
                    continue
                events = child / "events.jsonl"
                if not events.is_file():
                    continue
                _trim_torn_trailing_line(events)
                st = events.stat()
                anc_off, anc_b64, head_b64 = compute_file_anchors(events)
                cursor = MirrorCursor(
                    sid=child.name, remote=FileIncarnation(size=st.st_size),
                    committed_offset=st.st_size, read_offset=st.st_size, pending_bytes=0,
                    continuity_anchor_offset=anc_off, continuity_anchor_b64=anc_b64, head_anchor_b64=head_b64,
                    local_size=st.st_size, local_ino=st.st_ino, local_mtime_ns=st.st_mtime_ns,
                    mirrored=True, workspace_mirrored=(child / "workspace.yaml").is_file(),
                    state="quiet", idle_polls=0, discovery_generation=1,
                )
                rebuilt_items.append((st.st_mtime_ns, child.name, cursor))

        # Keep only the most recently written sessions in the immediate active set so
        # a rebuild at 10,000-session scale never blows past remote argv limits; the
        # remaining mirrored sessions stay in the rotating quiet verification ring.
        rebuilt_items.sort(key=lambda item: (-item[0], item[1]))
        for rank, (_mtime_ns, sid, cursor) in enumerate(rebuilt_items):
            cursor.state = "active" if rank < MAX_ACTIVE_TARGETS_PER_PROBE else "quiet"
            catalog.entries[sid] = cursor
        return catalog

    def current_generation(self, codespace: str) -> int | None:
        path = self.catalog_path(codespace)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return _optional_int(raw.get("catalog_generation"))
        except Exception:
            return None
        return None

    def save_fenced(self, catalog: VenueCatalog, *, expected_generation: int) -> bool:
        """Atomically persist ``catalog`` only if on-disk generation matches ``expected_generation``."""
        on_disk_gen = self.current_generation(catalog.codespace)
        if on_disk_gen is not None and on_disk_gen != expected_generation:
            log.warning(
                "transcript index fence tripped for %s: expected gen %s, found %s",
                catalog.codespace,
                expected_generation,
                on_disk_gen,
            )
            return False
        next_gen = expected_generation + 1
        target = self.catalog_path(catalog.codespace)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.parent / f".catalog.{os.getpid()}.{threading.get_ident()}.tmp"
        doc = catalog.to_dict()
        doc["catalog_generation"] = next_gen
        payload = json.dumps(doc, separators=(",", ":"), sort_keys=True)
        try:
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp, target)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        catalog.catalog_generation = next_gen
        try:
            st = target.stat()
            self._cache[(catalog.codespace, catalog.source_key)] = (st.st_mtime_ns, st.st_size, catalog)
        except OSError:
            self._cache.pop((catalog.codespace, catalog.source_key), None)
        return True

    def read_pending(self, codespace: str, sid: str) -> bytes:
        path = self.pending_path(codespace, sid)
        if not path.is_file():
            return b""
        return path.read_bytes()

    def write_pending(self, codespace: str, sid: str, data: bytes) -> None:
        path = self.pending_path(codespace, sid)
        if not data:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.parent / f".{sid}.{os.getpid()}.{threading.get_ident()}.part.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp, path)

    def clear_pending(self, codespace: str, sid: str) -> None:
        self.pending_path(codespace, sid).unlink(missing_ok=True)
        self.pending_workspace_path(codespace, sid).unlink(missing_ok=True)

    def save_pending_workspace(self, codespace: str, sid: str, data: bytes) -> None:
        path = self.pending_workspace_path(codespace, sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def take_pending_workspace(self, codespace: str, sid: str) -> bytes | None:
        path = self.pending_workspace_path(codespace, sid)
        if not path.is_file():
            return None
        content = path.read_bytes()
        path.unlink(missing_ok=True)
        return content

    def remove_index(self, codespace: str) -> None:
        """Delete all local index and pending-tail state for a pruned CodeSpace."""
        if not _CODESPACE.match(codespace or ""):
            return
        for key in [k for k in self._cache if k[0] == codespace]:
            self._cache.pop(key, None)
        target = self.index_dir(codespace)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    def reconcile_owed_snapshot(
        self,
        codespace: str,
        catalog: VenueCatalog | None = None,
        *,
        account: str = "",
    ) -> tuple[VenueCatalog | None, bool]:
        """Normalize every local ``events.jsonl`` in an owed (``.dirty``) mirror before publishing."""
        base = self._root / codespace / "session-state"
        if not base.is_dir():
            return catalog, False
        rebuilt = False
        if catalog is None:
            catalog, rebuilt = self.load_or_rebuild(codespace, account=account)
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
            if not self.validate_local_cursor(codespace, cur):
                reconciled = True
        return catalog, reconciled

    def validate_local_cursor(self, codespace: str, cursor: MirrorCursor) -> bool:
        """Validate ONE session's local mirror + pending files in O(1).

        Returns ``True`` if the cursor matched local disk, or ``False`` if it
        was reconciled (for example after a crash between appending to
        ``events.jsonl`` and committing ``catalog.json``).
        """
        events = self._events_path(codespace, cursor.sid)
        if not cursor.mirrored and cursor.committed_offset == 0 and cursor.pending_bytes == 0 and not events.is_file():
            return True
        changed = False
        if events.is_file():
            st = events.stat()
            if (
                st.st_size != cursor.committed_offset
                or st.st_size != cursor.local_size
                or (cursor.local_ino is not None and st.st_ino != cursor.local_ino)
                or (
                    cursor.local_mtime_ns is not None
                    and st.st_mtime_ns != cursor.local_mtime_ns
                )
            ):
                self.clear_pending(codespace, cursor.sid)
                _trim_torn_trailing_line(events)
                st = events.stat()
                anc_off, anc_b64, head_b64 = compute_file_anchors(events)
                cursor.committed_offset = st.st_size
                cursor.read_offset = st.st_size
                cursor.remote_base_offset = 0
                cursor.pending_bytes = 0
                cursor.pending_over_limit = False
                cursor.local_size = st.st_size
                cursor.local_ino = st.st_ino
                cursor.local_mtime_ns = st.st_mtime_ns
                cursor.continuity_anchor_offset = anc_off
                cursor.continuity_anchor_b64 = anc_b64
                cursor.head_anchor_b64 = head_b64
                # Clear cached remote incarnation so remote proves continuity against anchor.
                cursor.remote = FileIncarnation(size=st.st_size)
                cursor.mirrored = True
                cursor.state = "active"
                changed = True
        else:
            if cursor.committed_offset > 0 or cursor.local_size > 0:
                self.clear_pending(codespace, cursor.sid)
                cursor.committed_offset = 0
                cursor.read_offset = 0
                cursor.remote_base_offset = 0
                cursor.pending_bytes = 0
                cursor.pending_over_limit = False
                cursor.local_size = 0
                cursor.local_ino = None
                cursor.local_mtime_ns = None
                cursor.continuity_anchor_offset = 0
                cursor.continuity_anchor_b64 = ""
                cursor.head_anchor_b64 = ""
                cursor.remote = FileIncarnation()
                changed = True

        if cursor.pending_bytes > 0:
            ppath = self.pending_path(codespace, cursor.sid)
            if not ppath.is_file() or ppath.stat().st_size != cursor.pending_bytes:
                self.clear_pending(codespace, cursor.sid)
                cursor.pending_bytes = 0
                cursor.pending_over_limit = False
                if cursor.remote_base_offset > 0:
                    # Local anchors cannot represent remote bytes after an overflow skip;
                    # clear anchors and incarnation so the next probe resets cleanly.
                    cursor.remote_base_offset = 0
                    cursor.read_offset = cursor.committed_offset
                    cursor.continuity_anchor_offset = 0
                    cursor.continuity_anchor_b64 = ""
                    cursor.head_anchor_b64 = ""
                    cursor.remote = FileIncarnation()
                else:
                    anc_off, anc_b64, head_b64 = compute_file_anchors(events)
                    cursor.read_offset = cursor.committed_offset
                    cursor.continuity_anchor_offset = anc_off
                    cursor.continuity_anchor_b64 = anc_b64
                    cursor.head_anchor_b64 = head_b64
                    cursor.remote = FileIncarnation(size=cursor.committed_offset)
                changed = True
        return not changed

    def select_probe_plan(
        self,
        codespace: str,
        catalog: VenueCatalog,
        *,
        now: float | None = None,
        chunk: int,
        limits: dict[str, int] | None = None,
        discovery_interval_seconds: float = DEFAULT_DISCOVERY_INTERVAL_SECONDS,
        discovery_page_size: int = DEFAULT_DISCOVERY_PAGE_SIZE,
        quiet_verify_interval_seconds: float = DEFAULT_QUIET_VERIFY_INTERVAL_SECONDS,
        quiet_verify_batch_size: int = DEFAULT_QUIET_VERIFY_BATCH_SIZE,
        force_discovery: bool = False,
    ) -> tuple[ProbePlan, bool]:
        """Build a bounded probe plan from ``catalog`` without enumerating local history.

        Returns ``(plan, reconciled)`` where ``reconciled`` is ``True`` if any
        selected cursor had to be reconciled against local files on disk.
        """
        ts = time.time() if now is None else float(now)
        limits_map = limits or {}
        all_active = sorted(
            (sid for sid, cur in catalog.entries.items() if cur.state == "active"),
            key=lambda sid: (
                catalog.entries[sid].last_verified_at,
                sid,
            ),
        )
        # Preserve oldest-first verification order through byte-budget selection so
        # lexically later SIDs are never starved when fewer than MAX_ACTIVE fit.
        active_sids = all_active[:MAX_ACTIVE_TARGETS_PER_PROBE]

        quiet_due = (
            quiet_verify_batch_size > 0
            and catalog.initialized
            and (
                catalog.last_quiet_verify_at <= 0.0
                or ts - catalog.last_quiet_verify_at >= quiet_verify_interval_seconds
            )
        )
        quiet_batch: list[str] = []
        if quiet_due:
            quiet_all = sorted(
                sid for sid, cur in catalog.entries.items() if cur.state == "quiet"
            )
            if quiet_all:
                start_idx = 0
                if catalog.quiet_cursor_sid:
                    # Find first quiet sid strictly greater than quiet_cursor_sid.
                    lo, hi = 0, len(quiet_all)
                    while lo < hi:
                        mid = (lo + hi) // 2
                        if quiet_all[mid] > catalog.quiet_cursor_sid:
                            hi = mid
                        else:
                            lo = mid + 1
                    start_idx = 0 if lo >= len(quiet_all) else lo
                batch_n = min(quiet_verify_batch_size, len(quiet_all))
                for offset in range(batch_n):
                    quiet_batch.append(quiet_all[(start_idx + offset) % len(quiet_all)])

        discover_page = (
            force_discovery
            or not catalog.initialized
            or (
                discovery_page_size > 0
                and (
                    catalog.last_discovery_at <= 0.0
                    or ts - catalog.last_discovery_at >= discovery_interval_seconds
                )
            )
        )

        reconciled = False
        targets: list[RemoteProbeTarget] = []
        included_quiet: list[str] = []
        for is_active, sid_list, byte_budget in (
            (True, active_sids, MAX_ACTIVE_PAYLOAD_BYTES),
            (False, quiet_batch, MAX_QUIET_PAYLOAD_BYTES),
        ):
            used_bytes = 0
            group_count = 0
            for sid in sid_list:
                cursor = catalog.entries[sid]
                if not self.validate_local_cursor(codespace, cursor):
                    reconciled = True
                anc_len = (
                    cursor.read_offset - cursor.continuity_anchor_offset
                    if cursor.continuity_anchor_b64 and cursor.read_offset > cursor.continuity_anchor_offset
                    else 0
                )
                head_len = 0
                if cursor.head_anchor_b64 and cursor.read_offset > 0:
                    try:
                        head_len = min(len(base64.b64decode(cursor.head_anchor_b64)), cursor.read_offset)
                    except ValueError:
                        head_len = 0
                lim = max(1, int(limits_map.get(sid, chunk)))
                target = RemoteProbeTarget(
                    sid=sid,
                    read_offset=cursor.read_offset,
                    limit=lim,
                    mirrored=cursor.mirrored,
                    dev=cursor.remote.dev,
                    ino=cursor.remote.ino,
                    size=cursor.remote.size if cursor.remote.dev is not None or not cursor.mirrored else None,
                    mtime=cursor.remote.mtime,
                    ctime=cursor.remote.ctime,
                    anchor_offset=cursor.continuity_anchor_offset,
                    anchor_len=anc_len,
                    anchor_b64=cursor.continuity_anchor_b64,
                    head_len=head_len,
                    head_b64=cursor.head_anchor_b64,
                    workspace_needed=cursor.mirrored and not cursor.workspace_mirrored,
                    is_active=is_active,
                )
                est_bytes = (
                    len(target.sid)
                    + len(target.mtime)
                    + len(target.ctime)
                    + len(target.anchor_b64)
                    + len(target.head_b64)
                    + 64
                )
                if group_count > 0 and used_bytes + est_bytes > byte_budget:
                    break
                used_bytes += est_bytes
                group_count += 1
                targets.append(target)
                if not is_active:
                    included_quiet.append(sid)

        plan = ProbePlan(
            targets=tuple(targets),
            expected_root_sig=catalog.root_sig,
            expected_producer_sig=catalog.producer_catalog_sig,
            discover_page=discover_page,
            discovery_after_sid=catalog.discovery_after_sid,
            discovery_page_size=max(1, int(discovery_page_size)),
            quiet_batch_sids=tuple(included_quiet),
            cold_init=not catalog.initialized,
            planned_at=ts,
        )
        return plan, reconciled
