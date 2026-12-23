"""Content-free, source-qualified session accounting evidence; never an invoice."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict, cast

if TYPE_CHECKING:
    from agent_logger.sync.publication_directory import PublicationDirectory

ARTIFACT = "usage-evidence.json"
SCHEMA = "agent-logger.usage-evidence"
SHARD_SCHEMA = "agent-logger.usage-evidence-shard"
MAX_BYTES = 16 * 1024 * 1024
MAX_RECORDS = 20000
MAX_SHARDS = 64
MAX_SESSION_RECORDS = MAX_RECORDS * MAX_SHARDS
_DEDUPLICATION_NOTE = "source-qualified; competing sources are not additive"
_SHARD_NAME_RE = re.compile(r"^usage-evidence\.([1-9][0-9]*)\.([0-9a-f]{16})\.json$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHARD_HEADER_RESERVE = 1024
TEXT_FIELDS = frozenset({
    "created_at", "model", "agent_id", "parent_tool_call_id", "api_call_id",
    "usage_id", "source_session_id", "event_id",
})
INTEGER_FIELDS = frozenset({
    "turn_index", "input_tokens", "output_tokens", "cache_read_tokens",
    "cache_write_tokens", "reasoning_tokens", "total_nano_aiu", "sequence",
})
NUMBER_FIELDS = frozenset({"duration_ms", "request_multiplier"})
IDENTITY_FIELDS = (
    "created_at", "model", "agent_id", "parent_tool_call_id", "turn_index",
    "api_call_id", "source_session_id", "sequence", "usage_id", "event_id",
)

Scalar = str | int | float | None


class Observation(TypedDict):
    key: str
    source: str
    values: dict[str, Scalar]
    multiplicity: int


class UsageEvidenceError(ValueError):
    """Unsafe, incompatible, conflicting or incomplete accounting evidence."""


def usage_evidence_shard_name(index: int, sha256_hex: str) -> str:
    """Return the canonical content-addressed filename for a 1-based evidence shard."""
    if type(index) is not int or not 1 <= index <= MAX_SHARDS:
        raise UsageEvidenceError("accounting shard index is out of bounds")
    if not isinstance(sha256_hex, str) or not _SHA256_RE.fullmatch(sha256_hex):
        raise UsageEvidenceError("accounting shard digest is invalid")
    return f"usage-evidence.{index}.{sha256_hex[:16]}.json"


def usage_evidence_shard_number(member: str) -> int | None:
    """Return the 1-based shard index for a canonical evidence shard filename, else ``None``."""
    match = _SHARD_NAME_RE.fullmatch(member)
    if match is None:
        return None
    index = int(match.group(1))
    return index if 1 <= index <= MAX_SHARDS else None


def is_usage_evidence_member(member: str) -> bool:
    """Whether *member* is the primary evidence artifact or a canonical evidence shard."""
    return member == ARTIFACT or usage_evidence_shard_number(member) is not None


def evidence_lock_path(session: Path) -> Path:
    """Keep producer-only lock writes outside the signed session tree."""
    return session.with_name(f".{session.name}.usage-evidence.lock")


def validate_values(values: object) -> dict[str, Scalar]:
    """Reject extra fields and invalid scalars rather than transporting content."""
    if not isinstance(values, dict) or not values:
        raise UsageEvidenceError("accounting values must be a nonempty object")
    for key, value in values.items():
        if key not in TEXT_FIELDS | INTEGER_FIELDS | NUMBER_FIELDS:
            raise UsageEvidenceError("accounting field is outside the scalar allowlist")
        if value is None:
            continue
        if key in TEXT_FIELDS:
            if not isinstance(value, str) or len(value) > 2048:
                raise UsageEvidenceError("accounting text field is invalid")
        elif key in INTEGER_FIELDS:
            if type(value) is not int or value < 0:
                raise UsageEvidenceError("accounting integer field is invalid")
        elif (
            type(value) not in (int, float) or value < 0 or value > sys.float_info.max
            or (type(value) is float and not math.isfinite(value))
        ):
            raise UsageEvidenceError("accounting numeric field is invalid")
    return cast(dict[str, Scalar], dict(values))


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False)


def normalize_record(
    record: object, session_id: str, *, max_multiplicity: int = MAX_RECORDS,
) -> Observation:
    if not isinstance(record, dict) or record.get("session_id") != session_id:
        raise UsageEvidenceError("accounting session identity mismatch")
    source = record.get("source")
    if source not in ("session-store", "transcript"):
        raise UsageEvidenceError("unknown accounting source")
    values = validate_values(record.get("values"))
    if not values.get("created_at"):
        raise UsageEvidenceError("accounting timestamp is unavailable")
    if values.get("usage_id"):
        identity = {key: values.get(key) for key in ("usage_id", "source_session_id")}
        if source == "transcript" and values.get("sequence") is not None:
            identity["sequence"] = values["sequence"]
    elif values.get("event_id"):
        identity = {"event_id": values["event_id"]}
    else:
        identity = {key: values.get(key) for key in IDENTITY_FIELDS}
    key = hashlib.sha256(_canonical([source, session_id, identity]).encode()).hexdigest()
    multiplicity = record.get("multiplicity", 1)
    if type(multiplicity) is not int or not 1 <= multiplicity <= max_multiplicity:
        raise UsageEvidenceError("invalid observation multiplicity")
    return {"key": key, "source": source, "values": values, "multiplicity": multiplicity}


class UsageObservations:
    """Keyed aggregation of one source snapshot, with linear per-row work."""

    def __init__(
        self,
        session_id: str,
        *,
        max_records: int = MAX_RECORDS,
        max_multiplicity: int = MAX_RECORDS,
    ):
        self.session_id = session_id
        self._max_records = max_records
        self._max_multiplicity = max_multiplicity
        self._records: dict[str, Observation] = {}

    def add(self, record: object) -> None:
        self._add_normalized(
            normalize_record(record, self.session_id, max_multiplicity=self._max_multiplicity),
            replay=False,
        )

    def _add_normalized(self, record: Observation, *, replay: bool) -> None:
        key = record["key"]
        previous = self._records.get(key)
        if previous is None:
            self._records[key] = {**record, "values": dict(record["values"])}
            if len(self._records) > self._max_records:
                raise UsageEvidenceError("accounting record limit exceeded")
            return
        for field, value in record["values"].items():
            old = previous["values"].get(field)
            if old is not None and value is not None and old != value:
                raise UsageEvidenceError("conflicting source-qualified accounting observation")
            if old is None:
                previous["values"][field] = value
        native = any(record["values"].get(field) for field in ("usage_id", "event_id", "api_call_id"))
        count = (
            max(previous["multiplicity"], record["multiplicity"]) if replay or native
            else previous["multiplicity"] + record["multiplicity"]
        )
        if count > self._max_multiplicity:
            raise UsageEvidenceError("too many identical accounting observations")
        previous["multiplicity"] = count

    def merge_snapshot(self, incoming: UsageObservations) -> None:
        if incoming.session_id != self.session_id:
            raise UsageEvidenceError("accounting session identity mismatch")
        for record in incoming._records.values():
            self._add_normalized(record, replay=True)

    def records(self) -> list[Observation]:
        return [self._records[key] for key in sorted(self._records)]


def _validate_coverage(coverage: object) -> dict[str, str]:
    if (
        not isinstance(coverage, dict)
        or set(coverage) != {"session-store", "transcript"}
        or any(value not in ("captured", "missing") for value in coverage.values())
    ):
        raise UsageEvidenceError("accounting artifact coverage is invalid")
    return cast(dict[str, str], dict(coverage))


def _session_id_matches(
    actual: object,
    expected: str | None,
    *,
    accepted: frozenset[str] | None = None,
    case_insensitive: bool = False,
) -> bool:
    if not isinstance(actual, str) or not actual:
        return False
    if accepted is not None:
        return (actual.lower() if case_insensitive else actual) in accepted
    if expected is None:
        return True
    return actual.lower() == expected.lower() if case_insensitive else actual == expected


def load_sharded_evidence_manifest(
    manifest: dict[str, Any],
    read_member: Callable[[str, int], bytes | None],
    *,
    expected_session_id: str | None = None,
    accepted_session_ids: frozenset[str] | None = None,
    case_insensitive_session_id: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, str], list[str]]:
    """Validate a version-2 sharded manifest and read every referenced shard."""
    if (
        manifest.get("schema") != SCHEMA
        or type(manifest.get("version")) is not int
        or manifest.get("version") != 2
        or "records" in manifest
        or not _session_id_matches(
            manifest.get("session_id"),
            expected_session_id,
            accepted=accepted_session_ids,
            case_insensitive=case_insensitive_session_id,
        )
    ):
        raise UsageEvidenceError("accounting artifact schema is invalid")
    coverage = _validate_coverage(manifest.get("coverage"))
    manifest_session_id = cast(str, manifest["session_id"])
    shards = manifest.get("shards")
    record_count = manifest.get("record_count")
    if (
        not isinstance(shards, list)
        or not 1 <= len(shards) <= MAX_SHARDS
        or type(record_count) is not int
        or not 1 <= record_count <= MAX_SESSION_RECORDS
    ):
        raise UsageEvidenceError("accounting sharded manifest metadata is invalid")
    records: list[dict[str, Any]] = []
    shard_names: list[str] = []
    seen_keys: set[str] = set()
    for expected_index, entry in enumerate(shards, start=1):
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "record_count", "sha256", "bytes"}
        ):
            raise UsageEvidenceError("accounting shard entry is invalid")
        name = entry["name"]
        entry_count = entry["record_count"]
        entry_sha = entry["sha256"]
        entry_bytes = entry["bytes"]
        if (
            not isinstance(name, str)
            or type(entry_count) is not int
            or not 1 <= entry_count <= MAX_RECORDS
            or not isinstance(entry_sha, str)
            or not _SHA256_RE.fullmatch(entry_sha)
            or type(entry_bytes) is not int
            or not 1 <= entry_bytes <= MAX_BYTES
            or name != usage_evidence_shard_name(expected_index, entry_sha)
        ):
            raise UsageEvidenceError("accounting shard entry metadata is invalid")
        shard_raw = read_member(name, MAX_BYTES)
        if shard_raw is None:
            raise UsageEvidenceError(f"accounting evidence shard is missing: {name}")
        if (
            len(shard_raw) > MAX_BYTES
            or len(shard_raw) != entry_bytes
            or hashlib.sha256(shard_raw).hexdigest() != entry_sha
        ):
            raise UsageEvidenceError(f"accounting evidence shard integrity mismatch: {name}")
        try:
            shard_doc = json.loads(shard_raw)
        except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
            raise UsageEvidenceError(f"accounting evidence shard is corrupt: {name}") from exc
        if (
            not isinstance(shard_doc, dict)
            or shard_doc.get("schema") != SHARD_SCHEMA
            or type(shard_doc.get("version")) is not int
            or shard_doc.get("version") != 1
            or shard_doc.get("session_id") != manifest_session_id
            or type(shard_doc.get("shard_index")) is not int
            or shard_doc.get("shard_index") != expected_index
            or type(shard_doc.get("shard_count")) is not int
            or shard_doc.get("shard_count") != len(shards)
            or not isinstance(shard_doc.get("records"), list)
            or len(shard_doc["records"]) != entry_count
            or len(shard_doc["records"]) > MAX_RECORDS
        ):
            raise UsageEvidenceError(f"accounting evidence shard schema is invalid: {name}")
        for rec in shard_doc["records"]:
            if not isinstance(rec, dict):
                raise UsageEvidenceError("accounting observation is not an object")
            key = rec.get("key")
            if not isinstance(key, str) or not _SHA256_RE.fullmatch(key):
                raise UsageEvidenceError("accounting observation key is invalid")
            if key in seen_keys:
                raise UsageEvidenceError("duplicate accounting record across shards")
            seen_keys.add(key)
            records.append(rec)
        shard_names.append(name)
    if len(records) != record_count:
        raise UsageEvidenceError("accounting sharded manifest record count mismatch")
    return records, coverage, shard_names


def _load_session_evidence_with_version(
    expected_session_id: str | None,
    read_member: Callable[[str, int], bytes | None],
    *,
    accepted_session_ids: frozenset[str] | None = None,
    case_insensitive_session_id: bool = False,
    require_coverage: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], bytes | None, int | None]:
    """Read and validate v1 or v2 sharded usage evidence and return its schema version."""
    prior = read_member(ARTIFACT, MAX_BYTES)
    if prior is None:
        return [], {}, None, None
    if len(prior) > MAX_BYTES:
        raise UsageEvidenceError("accounting artifact byte limit exceeded")
    try:
        saved = json.loads(prior)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
        raise UsageEvidenceError("accounting artifact is corrupt") from exc
    if not isinstance(saved, dict) or saved.get("schema") != SCHEMA:
        raise UsageEvidenceError("accounting artifact schema is invalid")
    version = saved.get("version")
    if type(version) is int and version == 1:
        if (
            not _session_id_matches(
                saved.get("session_id"),
                expected_session_id,
                accepted=accepted_session_ids,
                case_insensitive=case_insensitive_session_id,
            )
            or not isinstance(saved.get("records"), list)
            or len(saved["records"]) > MAX_RECORDS
        ):
            raise UsageEvidenceError("accounting artifact schema is invalid")
        coverage = (
            _validate_coverage(saved.get("coverage"))
            if require_coverage or "coverage" in saved
            else {}
        )
        return saved["records"], coverage, prior, 1
    if type(version) is int and version == 2:
        records, coverage, _ = load_sharded_evidence_manifest(
            saved,
            read_member,
            expected_session_id=expected_session_id,
            accepted_session_ids=accepted_session_ids,
            case_insensitive_session_id=case_insensitive_session_id,
        )
        return records, coverage, prior, 2
    raise UsageEvidenceError("accounting artifact schema is invalid")


def load_session_evidence_from_reader(
    expected_session_id: str | None,
    read_member: Callable[[str, int], bytes | None],
    *,
    accepted_session_ids: frozenset[str] | None = None,
    case_insensitive_session_id: bool = False,
    require_coverage: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, str], bytes | None]:
    """Read and validate v1 or v2 sharded usage evidence via *read_member*."""
    records, coverage, prior, _ = _load_session_evidence_with_version(
        expected_session_id,
        read_member,
        accepted_session_ids=accepted_session_ids,
        case_insensitive_session_id=case_insensitive_session_id,
        require_coverage=require_coverage,
    )
    return records, coverage, prior


def _encode_bounded_json(payload: dict[str, Any], *, max_bytes: int = MAX_BYTES) -> bytes | None:
    output = bytearray()
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=True, allow_nan=False, indent=2)
    for part in encoder.iterencode(payload):
        output.extend(part.encode("utf-8"))
        if len(output) >= max_bytes:
            return None
    output.extend(b"\n")
    return bytes(output)


def _partition_records_into_shards(records: list[Observation]) -> list[list[Observation]]:
    """Pack sorted observations into shards each obeying MAX_RECORDS and MAX_BYTES."""
    if not records:
        return []
    encoder = json.JSONEncoder(sort_keys=True, ensure_ascii=True, allow_nan=False, indent=2)
    chunks: list[list[Observation]] = []
    current: list[Observation] = []
    current_bytes = _SHARD_HEADER_RESERVE
    for record in records:
        # Indented record inside a 2-space-indented "records" list adds ~4 spaces per line + ",\n".
        encoded = encoder.encode(record).encode("utf-8")
        record_bytes = len(encoded) + encoded.count(b"\n") * 4 + 8
        if record_bytes + _SHARD_HEADER_RESERVE >= MAX_BYTES:
            raise UsageEvidenceError("accounting artifact byte limit exceeded")
        if current and (
            len(current) >= MAX_RECORDS or current_bytes + record_bytes >= MAX_BYTES
        ):
            chunks.append(current)
            if len(chunks) >= MAX_SHARDS:
                raise UsageEvidenceError("accounting shard limit exceeded")
            current = []
            current_bytes = _SHARD_HEADER_RESERVE
        current.append(record)
        current_bytes += record_bytes
    if current:
        chunks.append(current)
    if len(chunks) > MAX_SHARDS:
        raise UsageEvidenceError("accounting shard limit exceeded")
    return chunks


def _build_sharded_artifacts(
    session_id: str, coverage: dict[str, str], combined: list[Observation],
) -> tuple[list[tuple[str, bytes]], bytes]:
    chunks = _partition_records_into_shards(combined)
    shard_count = len(chunks)
    shards_out: list[tuple[str, bytes]] = []
    manifest_shards: list[dict[str, Any]] = []
    for index, chunk in enumerate(chunks, start=1):
        shard_payload = {
            "schema": SHARD_SCHEMA,
            "version": 1,
            "session_id": session_id,
            "shard_index": index,
            "shard_count": shard_count,
            "records": chunk,
        }
        shard_bytes = _encode_bounded_json(shard_payload, max_bytes=MAX_BYTES)
        if shard_bytes is None:
            raise UsageEvidenceError("accounting artifact byte limit exceeded")
        digest = hashlib.sha256(shard_bytes).hexdigest()
        name = usage_evidence_shard_name(index, digest)
        shards_out.append((name, shard_bytes))
        manifest_shards.append(
            {
                "name": name,
                "record_count": len(chunk),
                "sha256": digest,
                "bytes": len(shard_bytes),
            }
        )
    manifest_payload = {
        "schema": SCHEMA,
        "version": 2,
        "session_id": session_id,
        "coverage": coverage,
        "deduplication": _DEDUPLICATION_NOTE,
        "record_count": len(combined),
        "shards": manifest_shards,
    }
    manifest_bytes = _encode_bounded_json(manifest_payload, max_bytes=MAX_BYTES)
    if manifest_bytes is None:
        raise UsageEvidenceError("accounting artifact byte limit exceeded")
    return shards_out, manifest_bytes


def _read_protected_member(
    directory: PublicationDirectory, name: str, max_bytes: int,
) -> bytes | None:
    try:
        with directory.open(name, protected=True) as stream:
            if os.fstat(stream.fileno()).st_size > max_bytes:
                raise UsageEvidenceError("accounting artifact byte limit exceeded")
            data = stream.read(max_bytes + 1)
    except FileNotFoundError:
        return None
    if len(data) > max_bytes:
        raise UsageEvidenceError("accounting artifact byte limit exceeded")
    return data


def _cleanup_unreferenced_shards(
    directory: PublicationDirectory, referenced: set[str],
) -> None:
    try:
        with os.scandir(directory.path if directory.fd is None else directory.fd) as entries:
            stale = [
                entry.name
                for entry in entries
                if usage_evidence_shard_number(entry.name) is not None
                and entry.name not in referenced
            ]
    except OSError:
        return
    for name in stale:
        try:
            directory.unlink(name)
        except OSError:
            pass


def merge_session_evidence_pages(
    session: Path,
    session_id: str,
    pages: Iterable[Sequence[object]],
    *,
    coverage: dict[str, str],
    allow_sharded: bool = False,
) -> bool:
    """Atomically merge bounded incoming pages into v1 or sharded v2 evidence.

    Normal sessions (``<= MAX_RECORDS`` and ``<= MAX_BYTES``) publish a single
    version-1 ``usage-evidence.json``. When *allow_sharded* is ``True``,
    oversized sessions publish immutable content-addressed shards
    ``usage-evidence.<n>.<hash16>.json`` first and commit a version-2
    ``usage-evidence.json`` manifest in one atomic rename, preserving the
    last-good artifact and its shards on any failure. When *allow_sharded* is
    ``False``, oversized sessions fail closed without mutating existing
    artifacts so mixed-version readers and essential-only transfers are never
    exposed to unsupported v2 manifests.
    """
    if session.name != session_id:
        raise UsageEvidenceError("accounting destination identity mismatch")
    if set(coverage) != {"session-store", "transcript"} or any(
        value not in ("captured", "missing") for value in coverage.values()
    ):
        raise UsageEvidenceError("invalid accounting coverage")
    from agent_logger.sync.lock import sync_lock
    from agent_logger.sync.provenance import short_unique_id
    from agent_logger.sync.publication_directory import publication_directory

    with publication_directory(session, create=False) as directory:
        with sync_lock(evidence_lock_path(session), timeout=0, wait=False) as acquired:
            if not acquired:
                raise UsageEvidenceError("accounting evidence writer is busy")
            old, _old_coverage, prior, prior_version = _load_session_evidence_with_version(
                session_id,
                lambda name, limit: _read_protected_member(directory, name, limit),
            )
            saved = UsageObservations(
                session_id,
                max_records=MAX_SESSION_RECORDS,
                max_multiplicity=MAX_SESSION_RECORDS,
            )
            for original in old:
                if not isinstance(original, dict):
                    raise UsageEvidenceError("accounting observation is not an object")
                saved.add(dict(original, session_id=session_id))
            replay = UsageObservations(
                session_id,
                max_records=MAX_SESSION_RECORDS,
                max_multiplicity=MAX_SESSION_RECORDS,
            )
            for page in pages:
                for incoming in page:
                    if not isinstance(incoming, dict):
                        raise UsageEvidenceError("accounting observation is not an object")
                    if incoming.get("session_id") != session_id:
                        raise UsageEvidenceError("accounting session identity mismatch")
                    replay.add(incoming)
            saved.merge_snapshot(replay)
            combined = saved.records()

            v1_bytes: bytes | None = None
            if len(combined) <= MAX_RECORDS:
                v1_payload = {
                    "schema": SCHEMA,
                    "version": 1,
                    "session_id": session_id,
                    "coverage": coverage,
                    "records": combined,
                    "deduplication": _DEDUPLICATION_NOTE,
                }
                v1_bytes = _encode_bounded_json(v1_payload, max_bytes=MAX_BYTES)

            if v1_bytes is not None:
                shards_to_write: list[tuple[str, bytes]] = []
                manifest_bytes = v1_bytes
            elif not allow_sharded:
                if len(combined) > MAX_RECORDS:
                    raise UsageEvidenceError("accounting record limit exceeded")
                raise UsageEvidenceError("accounting artifact byte limit exceeded")
            else:
                shards_to_write, manifest_bytes = _build_sharded_artifacts(
                    session_id, coverage, combined,
                )

            referenced_shards = {name for name, _ in shards_to_write}
            needs_shard_cleanup = bool(referenced_shards) or prior_version == 2
            if manifest_bytes == prior:
                if needs_shard_cleanup:
                    _cleanup_unreferenced_shards(directory, referenced_shards)
                return False
            newly_published: list[str] = []
            temporary_manifest = f"usage-evidence.json.{short_unique_id()}.tmp"
            committed = False
            try:
                for shard_name, shard_bytes in shards_to_write:
                    existing = _read_protected_member(directory, shard_name, MAX_BYTES)
                    if existing == shard_bytes:
                        continue
                    shard_tmp = f"{shard_name}.{short_unique_id()}.tmp"
                    try:
                        with directory.create(shard_tmp) as stream:
                            stream.write(shard_bytes)
                            stream.flush()
                            os.fsync(stream.fileno())
                        directory.replace(shard_tmp, shard_name)
                        newly_published.append(shard_name)
                    finally:
                        directory.unlink(shard_tmp)
                with directory.create(temporary_manifest) as stream:
                    stream.write(manifest_bytes)
                    stream.flush()
                    os.fsync(stream.fileno())
                directory.replace(temporary_manifest, ARTIFACT)
                committed = True
            finally:
                directory.unlink(temporary_manifest)
                if not committed:
                    prior_still_installed = False
                    try:
                        installed = _read_protected_member(directory, ARTIFACT, MAX_BYTES)
                        prior_still_installed = installed == prior
                    except (OSError, UsageEvidenceError):
                        prior_still_installed = False
                    if prior_still_installed:
                        for shard_name in newly_published:
                            try:
                                directory.unlink(shard_name)
                            except OSError:
                                pass
            if needs_shard_cleanup:
                _cleanup_unreferenced_shards(directory, referenced_shards)
            return True


def merge_session_evidence(
    session: Path,
    session_id: str,
    records: Sequence[object],
    *,
    coverage: dict[str, str],
    allow_sharded: bool = False,
) -> bool:
    """Atomically retain prior evidence; identical publication preserves mtime.

    Native IDs remain source-qualified. Weak identity collisions are explicit
    conflicts, and identical weak rows retain their observed multiplicity.
    Callers must not sum competing database/transcript observations.
    """
    return merge_session_evidence_pages(
        session, session_id, (records,), coverage=coverage, allow_sharded=allow_sharded,
    )
