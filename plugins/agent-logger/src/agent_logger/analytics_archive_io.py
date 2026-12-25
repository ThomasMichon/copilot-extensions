"""Single-pass bounded ZIP and TAR archive streaming helpers for analytics and corpus audit."""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, BinaryIO

from agent_logger import sessions
from agent_logger.journal_chain import (
    HEAD_SEGMENT,
    JournalChainStatus,
    OpenSegment,
    StreamingPrefixProbe,
    chain_status_from_prefixes,
    segment_number,
)
from agent_logger.session_codecs import (
    MAX_ARCHIVE_BYTES,
    ArchiveMemberDigest,
    Codec,
    TarGzCodec,
    _check_tar_trailer,
    _copy_and_digest,
    _ExactSizeReader,
    _open_bounded_tar,
    _open_zip,
    _validate_member_name,
    _validate_tar_entry,
    _zip_members,
)
from agent_logger.usage_ledger import (
    SCHEMA as _USAGE_EVIDENCE_SCHEMA,
    UsageEvidenceError,
    load_sharded_evidence_manifest,
    usage_evidence_shard_number,
)

MAX_META_SIDECAR_BYTES = 1 * 1024 * 1024  # 1 MiB for workspace.yaml / origin.json
MAX_USAGE_EVIDENCE_BYTES = 16 * 1024 * 1024  # 16 MiB matching usage_reader bounds

META_MEMBER_LIMITS: dict[str, int] = {
    "workspace.yaml": MAX_META_SIDECAR_BYTES,
    "origin.json": MAX_META_SIDECAR_BYTES,
    "usage-evidence.json": MAX_USAGE_EVIDENCE_BYTES,
}


_WRAPPER_RECOGNIZED_MEMBERS: frozenset[str] = frozenset({
    sessions.EVENTS_MEMBER,
    "usage-evidence.json",
    "workspace.yaml",
    "origin.json",
})


def detect_archive_wrapper_prefix(member_names: Iterable[str], session_id: str) -> str:
    """Return ``'<session_id>/'`` for a legacy wrapped archive, else ``''``.

    Recognizes a consistent ``<session_id>/`` wrapper when every member sits
    beneath ``<session_id>/``, stripped paths are unique, and at least one
    top-level session marker (``events.jsonl``, a rotated ``events.<n>.jsonl``,
    ``usage-evidence.json``, ``workspace.yaml``, or ``origin.json``) is present.
    """
    names = [m for m in member_names if m]
    if not names or sessions.EVENTS_MEMBER in names:
        return ""
    prefix = f"{session_id}/"
    if not all(name.startswith(prefix) and len(name) > len(prefix) for name in names):
        return ""
    stripped = [name[len(prefix) :] for name in names]
    if len(set(stripped)) != len(stripped):
        return ""
    has_marker = any(
        s in _WRAPPER_RECOGNIZED_MEMBERS or ("/" not in s and segment_number(s) is not None)
        for s in stripped
    )
    return prefix if has_marker else ""


def is_journal_segment_name(name: str) -> bool:
    return name == HEAD_SEGMENT or segment_number(name) is not None


def zip_read_member_bounded(
    zf: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    name: str,
    *,
    max_bytes: int,
) -> bytes | None:
    info = members.get(name)
    if info is None:
        return None
    if info.file_size > max_bytes:
        raise ValueError(f"session ZIP member exceeds its requested byte limit: {name!r}")
    with zf.open(info) as source:
        data = source.read(info.file_size + 1)
    if len(data) != info.file_size:
        raise ValueError(f"truncated session ZIP member: {info.filename!r}")
    return data


def zip_segment_opener(
    zf: zipfile.ZipFile,
    members: dict[str, zipfile.ZipInfo],
    wrapper_prefix: str,
) -> OpenSegment:
    """Open journal segments directly from an already-validated ``ZipFile``."""

    @contextmanager
    def opener(name: str) -> Iterator[Iterable[str] | None]:
        info = members.get(f"{wrapper_prefix}{name}")
        if info is None:
            yield None
            return
        with zf.open(info) as source:
            reader = _ExactSizeReader(source, info.file_size, info.filename)
            with io.BufferedReader(reader) as raw:
                with io.TextIOWrapper(
                    raw, encoding="utf-8", errors="replace", newline="\n"
                ) as text:
                    yield text

    return opener


def peek_tar_first_member_name(archive: Path) -> str | None:
    """Read only the first non-root TAR header under the codec's byte/header budgets."""
    with _open_bounded_tar(archive) as tar:
        for info in tar:
            cleaned = info.name.replace("\\", "/").lstrip("./")
            if cleaned or not info.isdir():
                return info.name
        return None


@contextmanager
def open_tar_member_bounded(
    archive: Path,
    member: str,
    *,
    abandon_signal: list[bool] | None = None,
    stop_on_rotated: list[bool] | None = None,
    capture_meta: dict[str, bytes | None] | None = None,
    capture_errors: dict[str, str] | None = None,
) -> Iterator[BinaryIO | None]:
    """Stream *member* lazily while enforcing the codec's full TAR budgets and checks.

    If *stop_on_rotated* is provided and a top-level rotated segment header
    (``events.<n>.jsonl``) is seen before *member*, appends ``True`` and exits
    immediately so callers can switch straight to single-pass staging without
    decompressing predecessor segments twice. If a captured metadata member
    exceeds its byte budget and *capture_errors* is provided, records the error
    without buffering so fallback-only members (like ``usage-evidence.json``)
    fail only when fallback accounting actually needs them.
    """
    target = _validate_member_name(member)
    names: set[str] = set()
    total = 0
    yielded = False
    with _open_bounded_tar(archive) as tar:
        for info in tar:
            name = _validate_tar_entry(info, names, total)
            if name is None:
                continue
            if (
                stop_on_rotated is not None
                and not yielded
                and "/" not in name
                and segment_number(name) is not None
            ):
                stop_on_rotated.append(True)
                yield None
                return
            if name == target:
                source = tar.extractfile(info)
                if source is None:
                    raise ValueError(f"missing session archive member: {info.name!r}")
                yielded = True
                with source:
                    reader = _ExactSizeReader(source, info.size, info.name)
                    with io.BufferedReader(reader) as stream:
                        yield stream
                if abandon_signal:
                    return
                total += info.size
                continue
            source = tar.extractfile(info)
            if source is None:
                raise ValueError(f"missing session archive member: {info.name!r}")
            should_capture = capture_meta is not None and (
                name in capture_meta
                or (
                    "usage-evidence.json" in capture_meta
                    and "/" not in name
                    and usage_evidence_shard_number(name) is not None
                )
            )
            if should_capture and capture_meta is not None:
                mlimit = META_MEMBER_LIMITS.get(name, MAX_USAGE_EVIDENCE_BYTES)
                if info.size > mlimit:
                    msg = (
                        f"session archive member {name!r} exceeds byte budget "
                        f"({info.size} > {mlimit})"
                    )
                    is_ue_member = name == "usage-evidence.json" or (
                        "/" not in name and usage_evidence_shard_number(name) is not None
                    )
                    if capture_errors is None or not is_ue_member:
                        raise ValueError(msg)
                    capture_errors[name] = msg
                    with source:
                        copied = _copy_and_digest(source, None, info.size, digest=False)
                    if copied.size != info.size:
                        raise ValueError(f"truncated session archive member: {info.name!r}")
                    total += copied.size
                    continue
                buf = io.BytesIO()
                with source:
                    copied = _copy_and_digest(source, buf, info.size, digest=False)
                if copied.size != info.size:
                    raise ValueError(f"truncated session archive member: {info.name!r}")
                capture_meta[name] = buf.getvalue()
                buf.close()
                total += copied.size
                continue
            with source:
                copied = _copy_and_digest(source, None, info.size, digest=False)
            if copied.size != info.size:
                raise ValueError(f"truncated session archive member: {info.name!r}")
            total += copied.size
        _check_tar_trailer(tar)
    if not yielded:
        yield None


def _hash_and_probe_stream(
    source: IO[bytes], expected_size: int, label: str, probe: StreamingPrefixProbe | None
) -> ArchiveMemberDigest:
    hasher = hashlib.sha256()
    size = 0
    while chunk := source.read(min(1024 * 1024, expected_size - size + 1)):
        size += len(chunk)
        if size > expected_size:
            raise ValueError("session archive member exceeds its byte budget")
        hasher.update(chunk)
        if probe is not None:
            probe.feed(chunk)
    if size != expected_size:
        raise ValueError(f"truncated session archive member: {label!r}")
    return ArchiveMemberDigest(size, hasher.hexdigest())


def audit_archive_single_pass(
    archive: Path, session_id: str
) -> tuple[dict[str, ArchiveMemberDigest], str, JournalChainStatus]:
    """Compute member digests, wrapper prefix, and journal-chain status in ONE pass.

    Zero temporary disk usage and one member decompression per file for both
    ZIP and TAR.GZ archives.
    """
    codec = sessions.codec_for_archive(archive)
    wrap_candidate = f"{session_id}/"

    def _probe_for(
        member_name: str,
        root_prefixes: dict[str, tuple[str | None, str | None, bool, bool]],
        wrapped_prefixes: dict[str, tuple[str | None, str | None, bool, bool]],
    ) -> tuple[
        StreamingPrefixProbe | None,
        tuple[dict[str, tuple[str | None, str | None, bool, bool]], str] | None,
    ]:
        if "/" not in member_name and is_journal_segment_name(member_name):
            return StreamingPrefixProbe(), (root_prefixes, member_name)
        if member_name.startswith(wrap_candidate):
            logical = member_name[len(wrap_candidate) :]
            if "/" not in logical and is_journal_segment_name(logical):
                return StreamingPrefixProbe(), (wrapped_prefixes, logical)
        return None, None

    if codec.name == "zip":
        with _open_zip(archive) as zf:
            members = _zip_members(zf)
            digests: dict[str, ArchiveMemberDigest] = {}
            root_prefixes: dict[str, tuple[str | None, str | None, bool, bool]] = {}
            wrapped_prefixes: dict[str, tuple[str | None, str | None, bool, bool]] = {}
            for name, info in members.items():
                probe, probe_target = _probe_for(name, root_prefixes, wrapped_prefixes)
                with zf.open(info) as source:
                    digests[name] = _hash_and_probe_stream(
                        source, info.file_size, info.filename, probe
                    )
                if probe is not None and probe_target is not None:
                    probe_target[0][probe_target[1]] = probe.finish()
            wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
            chain = chain_status_from_prefixes(wrapped_prefixes if wrap_prefix else root_prefixes)
            return digests, wrap_prefix, chain

    if isinstance(codec, TarGzCodec):
        digests = {}
        root_prefixes = {}
        wrapped_prefixes = {}
        names: set[str] = set()
        total = 0
        with _open_bounded_tar(archive) as tar:
            for tinfo in tar:
                tname = _validate_tar_entry(tinfo, names, total)
                if tname is None:
                    continue
                probe, probe_target = _probe_for(tname, root_prefixes, wrapped_prefixes)
                tsource = tar.extractfile(tinfo)
                if tsource is None:
                    raise ValueError(f"missing session archive member: {tinfo.name!r}")
                with tsource:
                    digests[tname] = _hash_and_probe_stream(
                        tsource, tinfo.size, tinfo.name, probe
                    )
                if probe is not None and probe_target is not None:
                    probe_target[0][probe_target[1]] = probe.finish()
                total += tinfo.size
            _check_tar_trailer(tar)
        wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
        chain = chain_status_from_prefixes(wrapped_prefixes if wrap_prefix else root_prefixes)
        return digests, wrap_prefix, chain

    from agent_logger.analytics_io import inspect_archive_journal_chain_bounded

    digests = codec.member_digests(archive)
    wrap_prefix = detect_archive_wrapper_prefix(digests.keys(), session_id)
    chain = inspect_archive_journal_chain_bounded(
        archive, session_id=session_id, wrapper_prefix=wrap_prefix
    )
    return digests, wrap_prefix, chain


def store_is_case_insensitive(store: Path) -> bool:
    """Detect whether *store* itself treats filenames case-insensitively without writing.

    Probes an entry inside *store* (respecting per-directory NTFS case
    sensitivity on Windows as well as macOS APFS and Linux/WSL mounts).
    """
    try:
        with os.scandir(store) as it:
            for entry in it:
                alt_name = entry.name.swapcase()
                if alt_name == entry.name:
                    continue
                st1 = entry.stat(follow_symlinks=False)
                try:
                    st2 = (store / alt_name).lstat()
                except FileNotFoundError:
                    return False
                except OSError:
                    break
                return (st1.st_dev, st1.st_ino) == (st2.st_dev, st2.st_ino)
    except OSError:
        pass
    for candidate in (store, store.parent):
        alt_name = candidate.name.swapcase()
        if alt_name == candidate.name:
            continue
        try:
            st1 = candidate.lstat()
            st2 = (candidate.parent / alt_name).lstat()
            return (st1.st_dev, st1.st_ino) == (st2.st_dev, st2.st_ino)
        except OSError:
            return False
    return False


def read_tar_metadata_single_pass(
    archive: Path,
    session_id: str,
    wanted: frozenset[str],
    *,
    member_limit: int | None = None,
) -> dict[str, bytes]:
    """Resolve wrapper layout and read bounded *wanted* metadata in ONE TAR scan."""
    wrap_candidate = f"{session_id}/"
    all_names: list[str] = []
    root_data: dict[str, bytes] = {}
    wrap_data: dict[str, bytes] = {}
    root_errs: dict[str, str] = {}
    wrap_errs: dict[str, str] = {}
    names: set[str] = set()
    total = 0

    with _open_bounded_tar(archive) as tar:
        for info in tar:
            name = _validate_tar_entry(info, names, total)
            if name is None:
                continue
            all_names.append(name)
            target_map: dict[str, bytes] | None = None
            err_map: dict[str, str] | None = None
            logical = ""
            if "/" not in name and name in wanted:
                target_map, err_map, logical = root_data, root_errs, name
            elif name.startswith(wrap_candidate):
                cand = name[len(wrap_candidate) :]
                if "/" not in cand and cand in wanted:
                    target_map, err_map, logical = wrap_data, wrap_errs, cand
            source = tar.extractfile(info)
            if source is None:
                raise ValueError(f"missing session archive member: {info.name!r}")
            if target_map is not None and err_map is not None:
                mlimit = (
                    member_limit
                    if member_limit is not None
                    else META_MEMBER_LIMITS.get(logical, MAX_META_SIDECAR_BYTES)
                )
                if info.size > mlimit:
                    err_map[logical] = (
                        f"session archive member {name!r} exceeds byte budget "
                        f"({info.size} > {mlimit})"
                    )
                    with source:
                        copied = _copy_and_digest(source, None, info.size, digest=False)
                else:
                    buf = io.BytesIO()
                    with source:
                        copied = _copy_and_digest(source, buf, info.size, digest=False)
                    target_map[logical] = buf.getvalue()
                    buf.close()
            else:
                with source:
                    copied = _copy_and_digest(source, None, info.size, digest=False)
            if copied.size != info.size:
                raise ValueError(f"truncated session archive member: {info.name!r}")
            total += copied.size
        _check_tar_trailer(tar)

    resolved_wrap = detect_archive_wrapper_prefix(all_names, session_id)
    chosen_errs = wrap_errs if resolved_wrap else root_errs
    if chosen_errs:
        first_key = sorted(chosen_errs)[0]
        raise ValueError(chosen_errs[first_key])
    return wrap_data if resolved_wrap else root_data


def codec_supports_bounded_staging(codec: Codec) -> bool:
    return type(codec).stage_members_bounded is not Codec.stage_members_bounded


def codec_supports_bounded_reads(codec: Codec) -> bool:
    return type(codec).read_member_bounded is not Codec.read_member_bounded


def stage_archive_selected(
    archive: Path,
    dest_dir: Path,
    session_id: str,
    *,
    include_meta: bool,
    wanted_meta: frozenset[str] | None = None,
    wrapper_prefix: str | None = None,
) -> tuple[str, Path, dict[str, Path], dict[str, str]]:
    """Run ONE strict bounded codec pass staging journal files and unshadowed metadata."""
    codec = sessions.codec_for_archive(archive)
    wrap_candidate = f"{session_id}/"
    active_meta = (
        wanted_meta
        if wanted_meta is not None
        else (frozenset(META_MEMBER_LIMITS) if include_meta else frozenset())
    )

    def _want_logical(logical: str) -> bool:
        return (
            is_journal_segment_name(logical)
            or logical in active_meta
            or (
                "usage-evidence.json" in active_meta
                and usage_evidence_shard_number(logical) is not None
            )
        )

    def _mapper(member: str) -> str | None:
        if wrapper_prefix is not None:
            if wrapper_prefix:
                if not member.startswith(wrapper_prefix):
                    return None
                logical = member[len(wrapper_prefix) :]
                return f"wrapped/{logical}" if _want_logical(logical) else None
            return f"root/{member}" if _want_logical(member) else None
        if "/" not in member and _want_logical(member):
            return f"root/{member}"
        if member.startswith(wrap_candidate):
            logical = member[len(wrap_candidate) :]
            if "/" not in logical and _want_logical(logical):
                return f"wrapped/{logical}"
        return None

    def _limit_for_logical(logical: str) -> int | None:
        if logical in META_MEMBER_LIMITS:
            return META_MEMBER_LIMITS[logical]
        if usage_evidence_shard_number(logical) is not None:
            return MAX_USAGE_EVIDENCE_BYTES
        return None

    def _member_limit(member: str) -> int | None:
        if "/" not in member:
            return _limit_for_logical(member)
        if member.startswith(wrap_candidate):
            logical = member[len(wrap_candidate) :]
            if "/" not in logical:
                return _limit_for_logical(logical)
        return None

    oversized_raw: dict[str, str] = {}

    def _record_oversized(name: str, size: int, limit: int) -> None:
        oversized_raw[name] = (
            f"session archive member {name!r} exceeds byte budget ({size} > {limit})"
        )

    if codec_supports_bounded_staging(codec):
        all_members, raw_staged = codec.stage_members_bounded(
            archive,
            dest_dir,
            _mapper,
            max_bytes=MAX_ARCHIVE_BYTES,
            member_limits=_member_limit,
            on_oversized=_record_oversized,
        )
    else:
        all_members = codec.list_members(archive)
        raw_staged = {}
        total_bytes = 0
        for member in all_members:
            mapped = _mapper(member)
            if mapped is None:
                continue
            mlimit = _member_limit(member)
            out_path = dest_dir / mapped
            out_path.parent.mkdir(parents=True, exist_ok=True)
            with codec.open_member(archive, member) as src:
                if src is None:
                    continue
                written = 0
                exceeded = False
                with out_path.open("wb") as dst:
                    while chunk := src.read(1024 * 1024):
                        written += len(chunk)
                        total_bytes += len(chunk)
                        if mlimit is not None and written > mlimit:
                            _record_oversized(member, written, mlimit)
                            exceeded = True
                            break
                        if total_bytes > MAX_ARCHIVE_BYTES:
                            raise ValueError("session archive exceeds staging byte budget")
                        dst.write(chunk)
                if exceeded:
                    out_path.unlink(missing_ok=True)
                    continue
            raw_staged[member] = out_path

    resolved = (
        wrapper_prefix
        if wrapper_prefix is not None
        else detect_archive_wrapper_prefix(all_members, session_id)
    )
    chosen_subdir = dest_dir / ("wrapped" if resolved else "root")
    staged_logical: dict[str, Path] = {}
    oversized_logical: dict[str, str] = {}
    for member, path in raw_staged.items():
        if resolved:
            if member.startswith(resolved):
                staged_logical[member[len(resolved) :]] = path
        elif "/" not in member:
            staged_logical[member] = path
    for member, msg in oversized_raw.items():
        if resolved:
            if member.startswith(resolved):
                oversized_logical[member[len(resolved) :]] = msg
        elif "/" not in member:
            oversized_logical[member] = msg
    return resolved, chosen_subdir, staged_logical, oversized_logical


def select_archive_refs_wrapper_aware(
    archived_root: Path,
    seen_live_ids: set[str],
    *,
    source_key: str,
    pair_stamp: Callable[[list[sessions.SessionRef]], str | None],
    live_case_insensitive: bool | None = None,
    validate_source: Callable[[], None] | None = None,
    validate_ref_fn: Callable[[sessions.SessionRef], None] | None = None,
    pair_cache: dict[str, str] | None = None,
    pair_cache_dirty: list[bool] | None = None,
) -> list[sessions.SessionRef]:
    """Select archived session refs with wrapper-aware multi-format agreement checks."""
    ci = store_is_case_insensitive(archived_root)
    cross_ci = ci and (ci if live_case_insensitive is None else live_case_insensitive)
    seen_keys = {s.casefold() if cross_ci else s for s in seen_live_ids}
    refs: list[sessions.SessionRef] = []
    by_key: dict[str, list[sessions.SessionRef]] = defaultdict(list)
    for entry in sorted(archived_root.iterdir(), key=lambda p: p.name):
        stem = sessions.archive_stem(entry)
        if stem is None:
            continue
        skey = stem.casefold() if ci else stem
        if validate_ref_fn is None and not entry.is_file():
            continue
        by_key[skey].append(
            sessions.SessionRef(id=stem, kind="archive", path=entry, store=archived_root)
        )
    for skey, cand_refs in sorted(by_key.items()):
        if any((r.id.casefold() if cross_ci else r.id) in seen_keys for r in cand_refs):
            continue
        if validate_source is not None:
            validate_source()
        if validate_ref_fn is not None:
            for ref in cand_refs:
                validate_ref_fn(ref)
        if len(cand_refs) == 1:
            refs.append(cand_refs[0])
            continue
        pair_key = f"pair::{source_key}::{skey}"
        pair_sig = pair_stamp(cand_refs)
        if pair_cache is not None and pair_sig is not None:
            cached_choice = pair_cache.get(pair_key)
            if cached_choice and cached_choice.startswith(f"{pair_sig}::"):
                chosen_name = cached_choice[len(pair_sig) + 2 :]
                matched = next((r for r in cand_refs if r.path.name == chosen_name), None)
                if matched is not None:
                    refs.append(matched)
                    continue
        expected: dict[str, Any] | None = None
        canonical_choice: sessions.SessionRef | None = None
        for ref in cand_refs:
            raw_digests = sessions.codec_for_archive(ref.path).member_digests(ref.path)
            wrap = detect_archive_wrapper_prefix(raw_digests.keys(), ref.id)
            logical = (
                {k[len(wrap) :]: v for k, v in raw_digests.items() if k.startswith(wrap)}
                if wrap
                else raw_digests
            )
            if not wrap and canonical_choice is None:
                canonical_choice = ref
            if expected is None:
                expected = logical
            elif logical != expected:
                raise ValueError(
                    "divergent session archive representations: "
                    f"{cand_refs[0].path} and {ref.path}"
                )
        chosen = canonical_choice or cand_refs[0]
        if pair_cache is not None and pair_sig is not None:
            pair_cache[pair_key] = f"{pair_sig}::{chosen.path.name}"
            if pair_cache_dirty is not None:
                pair_cache_dirty.append(True)
        refs.append(chosen)
    return refs


def parse_usage_evidence_bytes(
    raw: bytes | None,
    *,
    read_shard: Callable[[str, int], bytes | None] | None = None,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    if not raw:
        return []
    try:
        payload = json.loads(raw.lstrip(b"\xef\xbb\xbf"))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return []
    if not isinstance(payload, dict):
        return []
    if (
        payload.get("schema") == _USAGE_EVIDENCE_SCHEMA
        and type(payload.get("version")) is int
        and payload.get("version") == 2
    ):
        if read_shard is None:
            raise UsageEvidenceError("sharded usage evidence requires a shard reader")
        records, _, _ = load_sharded_evidence_manifest(
            payload,
            read_shard,
            expected_session_id=session_id,
            case_insensitive_session_id=True,
        )
    else:
        raw_records = payload.get("records")
        if not isinstance(raw_records, list):
            return []
        records = raw_records
    by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in records:
        if isinstance(rec, dict) and isinstance(rec.get("source"), str):
            by_source[rec["source"]].append(rec)
    if by_source.get("session-store"):
        return by_source["session-store"]
    return by_source.get("transcript", [])


def parse_usage_evidence_for_ref(
    ref: sessions.SessionRef,
    raw: bytes | None,
    *,
    read_adjacent: Callable[[str, int], bytes | None],
    read_fallback: Callable[[str, int], bytes | None],
) -> list[dict[str, Any]]:
    """Parse v1 or sharded v2 usage evidence, batching TAR.GZ shards in one pass."""
    if not raw:
        return []
    try:
        payload = json.loads(raw.lstrip(b"\xef\xbb\xbf"))
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return []
    if not (
        isinstance(payload, dict)
        and payload.get("schema") == _USAGE_EVIDENCE_SCHEMA
        and type(payload.get("version")) is int
        and payload.get("version") == 2
    ):
        return parse_usage_evidence_bytes(raw, session_id=ref.id)

    shards_raw = payload.get("shards")
    wanted = frozenset(
        entry["name"]
        for entry in (shards_raw if isinstance(shards_raw, list) else [])
        if isinstance(entry, dict) and isinstance(entry.get("name"), str)
    )
    reader = read_fallback
    if ref.is_archive and wanted:
        codec = sessions.codec_for_archive(ref.path)
        if isinstance(codec, TarGzCodec):
            cached = read_tar_metadata_single_pass(
                ref.path,
                ref.id,
                wanted,
                member_limit=MAX_USAGE_EVIDENCE_BYTES,
            )

            def _read_cached(name: str, limit: int) -> bytes | None:
                sidecar = read_adjacent(name, limit)
                if sidecar is not None:
                    return sidecar
                data = cached.get(name)
                if data is not None and len(data) > limit:
                    raise ValueError(f"{name} exceeds byte budget (> {limit})")
                return data

            reader = _read_cached
    return parse_usage_evidence_bytes(raw, read_shard=reader, session_id=ref.id)
