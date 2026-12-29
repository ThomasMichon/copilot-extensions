"""Receipt-backed foreign creators; claim acknowledgement never gates child execution."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
import stat
import time
import yaml
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, Iterator, cast

from . import app_footprint, owned_worktree as allocation, resource_producer as producer
from .resource_relationship import valid_request_id

if TYPE_CHECKING:
    from . import config as cfg, tracking
    from .tracking_claims import ClaimRef

_writing: ContextVar[frozenset[str]] = ContextVar("receiving_allocation_writes", default=frozenset())


def _parse_claim_ref(ref: str) -> ClaimRef | None:
    from . import tracking

    parse = cast("Callable[[str], ClaimRef | None]", getattr(tracking, "parse_claim_ref"))
    return parse(ref)


def _format_claim_ref(machine: str | None, project: str | None, worktree_id: str) -> str:
    from . import tracking

    render = cast("Callable[[str | None, str | None, str], str]", getattr(tracking, "format_claim_ref"))
    return render(machine, project, worktree_id)


def _require_ordinary_parent(record: tracking.WorktreeRecord) -> None:
    from . import config as cfg, record_reporting
    from .checkout_relocation_plan import read_record

    owner = _parse_claim_ref(record.owner_ref or "")
    if (
        owner is None or not owner.machine or not owner.project
        or owner.canonical() != record.owner_ref
        or not all(allocation._component(part) for part in (
            owner.machine, owner.project, owner.worktree_id, *([owner.session] if owner.session else []),
        ))
        or any(part in {".", ".."} or ":" in part for part in (owner.project, owner.worktree_id))
    ):
        raise ValueError("ordinary creator requires an exact qualified worktree reference")
    path = cfg.tracking_dir(owner.project) / f"{owner.worktree_id}.yaml"
    try:
        parent = read_record(path)
        record_reporting.apply_context(parent, record_reporting.local_context(path, parent.repo))
    except FileNotFoundError as error:
        raise ValueError("ordinary owned record has no proven local creator") from error
    except (yaml.YAMLError, KeyError, TypeError) as error:
        raise ValueError("ordinary creator ledger is malformed") from error
    if (
        (parent.repo, parent.worktree_id) != (owner.project, owner.worktree_id)
        or not record_reporting.same_reporter(record, parent)
    ):
        raise ValueError("ordinary creator ledger identity is unproven")
    if any(member.execution_machine != owner.machine for member in (record, parent)):
        from machine_transport import find_machine_entry
        from . import execution_spaces, tracking_lookup

        if tracking_lookup.original_owned_claim(record, parent) is None:
            raise ValueError("ordinary owned record has no proven local creator")
        try:
            for member in (record, parent):
                if member.execution_machine == owner.machine:
                    continue
                receiving = execution_spaces.project_record_config(member)
                entries = execution_spaces.registry_for_config(receiving)
                if find_machine_entry(entries, owner.machine, reject_ambiguous=True) is not None and not (
                    execution_spaces.require_owner_identity(owner.machine, receiving, canonical_ref=False)
                ):
                    raise ValueError("ordinary owned record has no proven local creator")
        except (OSError, RuntimeError, TypeError, yaml.YAMLError) as error:
            raise ValueError("ordinary owned record has no proven local creator") from error
    ref = _format_claim_ref(owner.machine, record.repo, record.worktree_id)
    claims = [claim for claim in parent.resources if claim.kind == "worktree" and claim.ref == ref]
    if (
        len(claims) != 1 or claims[0].state not in {"at-rest", "released"}
        or claims[0].metadata_opaque or claims[0].has_producer
        or any(claim.metadata_opaque for claim in parent.resources)
        or claims[0].handoff_bundle
    ):
        raise ValueError("ordinary creator responsibility is missing, unsettled or requires its original producer")
    from . import claim_handoffs

    if claim_handoffs.active_bundle_for_claim(
        _format_claim_ref(owner.machine, parent.repo, parent.worktree_id),
        claims[0].ref, maximum_bytes=1024 * 1024,
    ):
        raise ValueError("ordinary creator responsibility is handoff-reserved")


@contextmanager
def _original_snapshot_lock(stream: BinaryIO, path: Path) -> Iterator[None]:
    if os.name != "nt":
        raise ValueError("original receiving classification requires qualified native locking")
    import msvcrt

    locking = cast("Callable[[int, int, int], None]", getattr(msvcrt, "locking"))
    shared_nonblocking = cast(int, getattr(msvcrt, "LK_NBRLCK"))
    unlock = cast(int, getattr(msvcrt, "LK_UNLCK"))

    before = os.fstat(stream.fileno())
    # SQLite's pending, reserved and shared lock bytes lie beyond database data.
    stream.seek(0x40000000)
    try:
        locking(stream.fileno(), shared_nonblocking, 512)
    except OSError as error:
        raise ValueError("original receiving classification is busy") from error
    try:
        yield
        try:
            named = path.lstat()
        except FileNotFoundError as error:
            raise ValueError("original receiving classification changed during inspection") from error
        if not os.path.samestat(before, named) or (
            before.st_size, before.st_mtime_ns
        ) != (named.st_size, named.st_mtime_ns):
            raise ValueError("original receiving classification changed during inspection")
    finally:
        stream.seek(0x40000000)
        locking(stream.fileno(), unlock, 512)


def _require_no_original_sidecars(path: Path) -> None:
    if any(os.path.lexists(str(path) + suffix) for suffix in ("-journal", "-wal", "-shm")):
        raise ValueError("original receiving classification is busy or retains incomplete store sidecars")


def has_retained_receiving_operation(
    record: tracking.WorktreeRecord, records: Path, *, lock_snapshot: bool = True,
    unversioned: bool = False,
) -> bool:
    """Classify a journal-backed receipt hint without recovery or index upgrades."""
    if not unversioned and (not record.owner_ref or not record.creation_nonce):
        return False
    require_parent = bool(record.owner_ref)
    path = records.parent / "workspace-creation.sqlite3"
    _require_no_original_sidecars(path)
    if not lock_snapshot:
        return _classify_retained_receiving_operation(
            record, records, require_parent=require_parent, any_creation=unversioned,
        )
    try:
        info = path.lstat()
    except FileNotFoundError:
        if require_parent:
            _require_ordinary_parent(record)
        return False
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("original receiving classification is redirected or unsupported")
    stream = path.open("rb")
    with stream, _original_snapshot_lock(stream, path):
        return _classify_retained_receiving_operation(
            record, records, require_parent=require_parent, any_creation=unversioned,
        )


def orphan_retains_receiving_operation(record: tracking.WorktreeRecord, records: Path) -> bool:
    """Classify receiving custody for a child whose creator is proven gone.

    Receiving journal rows still refuse, but a non-receiving child no longer
    needs its creator's ledger, which the caller has proven absent. Without
    qualified native locking, the classifier's stable-snapshot checks (no
    SQLite sidecar, identical identity, size and mtime around an immutable
    read) stand in for the shared lock.
    """
    if not record.owner_ref or not record.creation_nonce:
        return False
    if os.name != "nt":
        return _classify_retained_receiving_operation(record, records, require_parent=False)
    path = records.parent / "workspace-creation.sqlite3"
    _require_no_original_sidecars(path)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("original receiving classification is redirected or unsupported")
    stream = path.open("rb")
    with stream, _original_snapshot_lock(stream, path):
        return _classify_retained_receiving_operation(record, records, require_parent=False)


def _classify_retained_receiving_operation(
    record: tracking.WorktreeRecord, records: Path, *, require_parent: bool = True,
    any_creation: bool = False,
) -> bool:
    path = records.parent / "workspace-creation.sqlite3"
    try:
        before = path.lstat()
    except FileNotFoundError:
        _require_no_original_sidecars(path)
        if require_parent:
            _require_ordinary_parent(record)
        return False
    sidecars = ("-journal", "-wal", "-shm")
    if (
        not stat.S_ISREG(before.st_mode) or path.is_symlink()
        or getattr(before, "st_file_attributes", 0) & 0x400
        or before.st_size > 16 * 1024 * 1024
        or any(os.path.lexists(str(path) + suffix) for suffix in sidecars)
    ):
        raise ValueError("original receiving classification is busy, redirected or unsupported")
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        from . import failure_telemetry
        failure_telemetry.note_failure_reason("rollback_journal_error")
        raise ValueError("original receiving classification requires a quiescent rollback journal")
    try:
        connection = sqlite3.connect(
            app_footprint.sqlite_file_uri(path, "mode=ro&immutable=1"), uri=True, timeout=1,
        )
    except sqlite3.Error as error:
        raise ValueError("original receiving classification is unavailable or malformed") from error
    deadline = time.monotonic() + 3
    connection.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
    from . import creation_requests

    try:
        if any_creation and connection.execute(
            "SELECT 1 FROM creations WHERE version IS NULL OR version != ? LIMIT 1",
            (creation_requests.SCHEMA_VERSION,),
        ).fetchone():
            raise ValueError("original receiving classification has an unsupported version")
        rows = connection.execute(
            "SELECT version,json_type(facts,'$.receiving_allocation') FROM creations WHERE ("
            "json_extract(worktree,'$.id')=? OR json_extract(worktree,'$.worktree.id')=? OR ("
            "json_extract(facts,'$.receiving_allocation.origin')=? AND ("
            "json_extract(worktree,'$.creation_nonce')=? OR json_extract(worktree,'$.worktree.creation_nonce')=?))) LIMIT 2",
            (record.worktree_id, record.worktree_id, record.owner_ref, record.creation_nonce, record.creation_nonce),
        ).fetchall()
    except sqlite3.Error as error:
        raise ValueError("original receiving classification is unavailable or malformed") from error
    finally:
        connection.close()
    after = path.lstat()
    if (
        not os.path.samestat(before, after)
        or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        or any(os.path.lexists(str(path) + suffix) for suffix in sidecars)
    ):
        raise ValueError("original receiving classification changed during inspection")
    if any(row[0] != creation_requests.SCHEMA_VERSION for row in rows):
        raise ValueError("original receiving classification has an unsupported version")
    if len(rows) > 1:
        raise ValueError("original receiving classification is ambiguous")
    receiving = bool(rows) if any_creation else any(row[1] is not None for row in rows)
    if not receiving and require_parent:
        _require_ordinary_parent(record)
    return receiving


@dataclass(frozen=True)
class ReceivingAllocation:
    origin: str
    request_id: str
    token: str
    target: dict[str, Any]

    @classmethod
    def from_fields(cls, value: object) -> ReceivingAllocation:
        if not isinstance(value, dict) or set(value) != {"origin", "request_id", "token", "target"}:
            raise ValueError("invalid receiving allocation fields")
        allocation.qualified_ref(value["origin"])
        if not valid_request_id(value["request_id"]) or not producer.is_valid_token(value["token"]):
            raise ValueError("invalid receiving allocation request identity")
        if not allocation.valid_target(value["target"]):
            raise ValueError("invalid receiving allocation target")
        allocation.require_lifecycle_capacity(
            value["origin"], value["request_id"], value["token"], value["target"],
        )
        return cls(value["origin"], value["request_id"], value["token"], copy.deepcopy(value["target"]))

    def to_fields(self) -> dict[str, Any]:
        return {
            "origin": self.origin, "request_id": self.request_id, "token": self.token,
            "target": copy.deepcopy(self.target),
        }

    @property
    def key(self) -> str:
        # A changed token is a conflict under the same logical request, not
        # permission to create another child.
        logical = producer.canonical_json([self.origin, self.request_id])
        return "owned-worktree-v1:" + hashlib.sha256(logical.encode("ascii")).hexdigest()

    def require_current(self, config: cfg.Config) -> None:
        from .execution_spaces import current_execution_context

        self.from_fields(self.to_fields())
        context = current_execution_context(config)
        if (
            self.target["machine"] != context.execution_machine
            or self.target["project"] != config.repo_name
        ):
            raise ValueError("receiving allocation does not select this execution space/project")

    def receipt(self, record: tracking.WorktreeRecord) -> dict[str, Any]:
        identity = record_identity(record) if record.receiving_allocation_present else (
            allocation.AllocationIdentity.from_dict({
                "ref": f"{self.target['machine']}/{self.target['project']}/{record.worktree_id}",
                "creation_nonce": record.creation_nonce,
                "path": record.worktree_path, "branch": record.branch,
            })
        )
        return {
            "schema": allocation.SCHEMA, "version": allocation.VERSION,
            **self.to_fields(), "identity": identity.to_dict(), "phase": "created",
        }

    def require_planned_identity(
        self, worktree_id: str, creation_nonce: str, path: str, branch: str,
    ) -> None:
        allocation.AllocationIdentity.from_dict({
            "ref": f"{self.target['machine']}/{self.target['project']}/{worktree_id}",
            "creation_nonce": creation_nonce, "path": path, "branch": branch,
        })


def record_identity(record: tracking.WorktreeRecord) -> allocation.AllocationIdentity:
    receipt = record.receiving_allocation
    original = (
        allocation.AllocationIdentity.from_dict(receipt["identity"])
        if record.receiving_allocation_present and isinstance(receipt, dict) and "identity" in receipt
        else None
    )
    current = allocation.AllocationIdentity.from_dict({
        "ref": original.ref if original is not None else _format_claim_ref(
            record.execution_machine, record.repo, record.worktree_id,
        ),
        "creation_nonce": record.creation_nonce,
        "path": record.worktree_path, "branch": record.branch,
    })
    if original is not None:
        subject = _parse_claim_ref(original.ref)
        if (
            subject is None or not subject.is_qualified
            or (subject.project, subject.worktree_id, original.creation_nonce, original.branch)
            != (record.repo, record.worktree_id, current.creation_nonce, current.branch)
        ):
            raise ValueError("receiving allocation identity conflicts with the child incarnation")
        if original.path != current.path:
            from .receiving_relocation import require_current_location

            require_current_location(record, original)
        return original
    return current


def parsed_receipt(record: tracking.WorktreeRecord) -> ReceivingAllocation:
    value = record.receiving_allocation
    if not record.receiving_allocation_present or not isinstance(value, dict) or set(value) != {
        "schema", "version", "origin", "request_id", "token", "target", "identity", "phase",
    }:
        raise ValueError("missing or malformed receiving allocation receipt")
    if (
        value["schema"] != allocation.SCHEMA or type(value["version"]) is not int
        or value["version"] != allocation.VERSION or value["phase"] not in ("created", "linked")
    ):
        raise ValueError("unsupported receiving allocation receipt")
    admission = ReceivingAllocation.from_fields({
        key: value[key] for key in ("origin", "request_id", "token", "target")
    })
    identity = record_identity(record)
    if (
        value["identity"] != identity.to_dict() or record.owner_ref != admission.origin
        or allocation.qualified_ref(identity.ref)[:2] != (
            admission.target["machine"], admission.target["project"],
        )
    ):
        raise ValueError("receiving allocation receipt does not match the child/creator")
    return admission


def require_record(
    record: tracking.WorktreeRecord, config: cfg.Config, *, local_record: bool = False,
) -> None:
    """Prove the local creation journal; no origin connection or linked phase needed."""
    from . import creation_requests

    admission = parsed_receipt(record)
    if local_record:
        if admission.target["project"] != config.repo_name:
            raise ValueError("receiving allocation does not select this local project")
    else:
        admission.require_current(config)
    row = creation_requests.inspect(config, admission.key)
    if row is None or row["status"] not in {"pending", "complete", "terminal"}:
        raise ValueError("receiving allocation has no retained creation operation")
    if producer.canonical_json(row["facts"].get("receiving_allocation")) != producer.canonical_json(admission.to_fields()):
        raise ValueError("receiving allocation conflicts with its original creation facts")
    saved = row["worktree"]
    if row["status"] in {"complete", "terminal"}:
        if not isinstance(saved, dict) or saved.get("creation_nonce") != record.creation_nonce:
            raise ValueError("receiving allocation has a different creation nonce")
        saved = saved.get("worktree")
    elif not isinstance(saved, dict) or saved.get("creation_nonce") != record.creation_nonce:
        raise ValueError("receiving allocation was not reserved before creation")
    if not isinstance(saved, dict) or any(
        saved.get(key) != value for key, value in {
            "id": record.worktree_id, "repo": record.repo,
            "branch": record.branch, "path": record_identity(record).path,
        }.items()
    ):
        raise ValueError("receiving allocation conflicts with its journaled child")
    _require_retained_finality(record, row, admission)


def _require_retained_finality(
    record: tracking.WorktreeRecord, row: dict[str, Any], admission: ReceivingAllocation,
) -> None:
    from .receiving_creation_journal import concluded_identity

    concluded = concluded_identity(row, admission)
    if concluded is None:
        return
    identity, status = concluded
    if (
        identity != record_identity(record)
        or record.status not in {"finalized", "archived"}
        or status == "archived" and record.status != "archived"
    ):
        raise ValueError("receiving allocation is concluded; reopening or downgrading requires new ownership")


def recover_missing(
    record: tracking.WorktreeRecord, records: Path, *, upgrade_journal: bool = True,
) -> bool:
    """Old writers may omit a field, but cannot create journal-backed provenance."""
    from . import creation_requests

    if record.receiving_allocation_present or not record.owner_ref or not record.creation_nonce:
        return False
    path = records.parent / "workspace-creation.sqlite3"
    if not path.exists():
        return False
    if (
        record.yaml_path.is_symlink()
        or record.yaml_path.resolve() != (records / f"{record.worktree_id}.yaml").resolve()
    ):
        raise ValueError("receiving recovery ledger is redirected")
    connection = sqlite3.connect(
        app_footprint.sqlite_file_uri(path, "mode=ro", resolve=False), uri=True, timeout=5,
    )
    try:
        try:
            if not any(
                row[1] == creation_requests.RECEIVING_IDENTITY_INDEX
                for row in connection.execute("PRAGMA index_list(creations)")
            ):
                if not upgrade_journal:
                    return False
                # Legacy journals are upgraded once, never scanned on every
                # ordinary record save. New creation writers install the index.
                upgrade = creation_requests._connection(path)
                upgrade.close()
            rows = connection.execute(
                "SELECT key_digest, version, facts, status, worktree FROM creations "
                f"INDEXED BY {creation_requests.RECEIVING_IDENTITY_INDEX} "
                "WHERE json_extract(facts, '$.receiving_allocation.origin')=? "
                "AND json_extract(worktree, '$.creation_nonce')=?",
                (record.owner_ref, record.creation_nonce),
            ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"cannot recover original receiving operation: {exc}") from exc
    finally:
        connection.close()
    matches = []
    for digest, version, raw_facts, status, raw_saved in rows:
        if version != creation_requests.SCHEMA_VERSION or status not in {"pending", "complete", "terminal"}:
            raise ValueError("unsupported receiving recovery operation")
        facts, saved = json.loads(raw_facts), json.loads(raw_saved)
        child = saved if status == "pending" else saved.get("worktree")
        if not isinstance(child, dict) or any(
            child.get(key) != value for key, value in {
                "id": record.worktree_id, "repo": record.repo,
                "branch": record.branch, "path": record.worktree_path,
            }.items()
        ):
            continue
        admission = ReceivingAllocation.from_fields(facts["receiving_allocation"])
        if digest != hashlib.sha256(admission.key.encode()).hexdigest():
            raise ValueError("receiving recovery facts are not the original journal key")
        _require_retained_finality(record, {"facts": facts, "status": status, "worktree": saved}, admission)
        receipt = admission.receipt(record)
        receipt["phase"] = saved.get("receiving_phase", "created")
        matches.append(receipt)
    if not matches:
        return False
    if len(matches) != 1:
        raise ValueError("ambiguous original receiving operation")
    record.receiving_allocation = matches[0]
    record.receiving_allocation_present = True
    parsed_receipt(record)
    return True


@contextmanager
def transaction(path: Path) -> Iterator[None]:
    """Confine first-save/ack receipt changes to the receiving owner."""
    token = _writing.set(_writing.get() | {str(path.resolve())})
    try:
        yield
    finally:
        _writing.reset(token)


def preserve(
    record: tracking.WorktreeRecord, current: tracking.WorktreeRecord | None, path: Path,
) -> None:
    """Generic and stale writers cannot forge, erase or roll back receiving custody."""
    if current is not None and not current.receiving_allocation_present:
        from .checkout_relocation_state import owns

        if owns(path):
            if has_retained_receiving_operation(current, path.parent):
                raise ValueError("relocation cannot recover missing original receiving metadata")
        else:
            recover_missing(current, path.parent)
    authorized = str(path.resolve()) in _writing.get()
    if current is not None and current.receiving_allocation_present:
        if current.status in {"finalized", "archived"} and (
            record.status not in {"finalized", "archived"}
            or current.status == "archived" and record.status != "archived"
        ):
            raise ValueError("receiving allocation is concluded; reopening requires new ownership")
        if authorized:
            parsed_receipt(current)
            parsed_receipt(record)
            old = current.receiving_allocation
            new = record.receiving_allocation
            if (
                not isinstance(old, dict) or not isinstance(new, dict)
                or {key: value for key, value in old.items() if key != "phase"}
                != {key: value for key, value in new.items() if key != "phase"}
                or old["phase"] not in ("created", "linked")
                or old["phase"] == "linked" and new["phase"] != "linked"
            ):
                raise ValueError("receiving allocation identity is immutable")
        else:
            record.receiving_allocation = copy.deepcopy(current.receiving_allocation)
            record.receiving_allocation_present = True
            record.owner_ref = current.owner_ref
            record.creation_nonce = current.creation_nonce
        try:
            admission = parsed_receipt(current)
        except ValueError:
            # Generic writes retain malformed bytes; they never grant mutation
            # authority, which still requires the complete parsed receipt.
            return
        from . import creation_requests

        row = creation_requests.inspect_journal(
            path.parent.parent / "workspace-creation.sqlite3", admission.key,
        )
        if row is not None:
            _require_retained_finality(record, row, admission)
        return
    if record.receiving_allocation_present:
        if current is not None or not authorized:
            raise ValueError("receiving allocation requires the original creation transaction")
        parsed_receipt(record)


def persist_conclusion(record: tracking.WorktreeRecord) -> None:
    """Run after the actual record save, retaining finality in its original journal."""
    if record.receiving_allocation_present and record.status in {"finalized", "archived"}:
        from .execution_spaces import project_record_config
        from .receiving_creation_journal import note_conclusion

        note_conclusion(record, project_record_config(record))


def serialized_receipt(record: tracking.WorktreeRecord) -> str:
    """Keep unknown receipt bytes structurally visible, including malformed values."""
    return yaml.safe_dump(
        {"receiving_allocation": record.receiving_allocation},
        default_flow_style=False, sort_keys=False,
    ) if record.receiving_allocation_present else ""
