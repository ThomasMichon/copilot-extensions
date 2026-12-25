"""Explicit slot and front-door recovery for Manager self-installation."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from dataclasses import asdict
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any
import uuid

from .self_install_frontdoor_files import open_transaction_stage
from .self_install_selector_recovery import Disposition, SELECTORS, selector_disposition

if TYPE_CHECKING:
    from zdd.routing import Endpoint

log = logging.getLogger(__name__)
_ESCROW_SCHEMA = "worktree-manager.frontdoor-rollback-v1"
_ESCROW_LIMIT = 8192


def check_provider_registry_parents(path: Path) -> None:
    for parent in reversed(path.absolute().parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise OSError(f"Manager provider registry parent is indirect or not a directory: {parent}")


def require_manager_card_destination(path: Path) -> None:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise OSError(f"Manager provider registration is indirect or not a regular file: {path}")
        document = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError, RecursionError):
        return
    provider = document.get("provider") if isinstance(document, dict) else None
    if isinstance(provider, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", provider) and provider != "worktree-manager":
        raise ValueError(f"Provider registration belongs to another provider: {path}")


def advisory_card_lease(path: Path, root: Path, publication: ModuleType) -> AbstractContextManager[int]:
    path = publication.absolute(path)
    lease: AbstractContextManager[int] = publication.lease_component()._kernel_lease(
        path.parent, publication.group(root, path), kind="publication", shared=False, timeout=0.1,
    )
    return lease


def _journal(path: Path) -> Path:
    return path.with_name(f".{path.name}.manager-rollback.json")


def _write_journal(path: Path, record: dict[str, Any], publication: ModuleType, before: Any = None) -> None:
    fd, name = publication._temporary_file(path.parent, ".manager-rollback-")
    stage = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(record, sort_keys=True) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        journal = _journal(path)
        if before is None:
            publication._publish_receipt(stage, journal)
        else:
            if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != before:
                raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
            publication.replace_selector(stage, journal)
        if sys.platform != "win32":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        stage.unlink(missing_ok=True)


def _reserve_backup(
    path: Path, original: Any, publication: ModuleType, root: Path | None, generation: str | None,
    project_attempt: str | None = None,
) -> Path | None:
    backup = path.with_name(f".{path.name}.{uuid.uuid4().hex}.rollback") if original is not None else None
    links = path.lstat().st_nlink if original is not None else 0
    record: dict[str, Any] = {
        "schema": _ESCROW_SCHEMA, "target": str(path), "backup": backup.name if backup is not None else None,
        "original": asdict(original) if original is not None else None,
    }
    if root is not None and generation is not None:
        record.update(root=str(root), generation=generation)
    if project_attempt is not None:
        record["project_attempt"] = project_attempt
    if links != 1:
        record.update(strategy="rename", links=links)
    _write_journal(path, record, publication)
    return backup


def _check_link(path: Path, original: Any, *, links: int, exact: bool = True) -> None:
    info = path.lstat()
    # Windows name-based stats synthesize execute bits from extensions.
    if (
        not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
        or (info.st_dev, info.st_ino, info.st_nlink) != (original.device, original.inode, links)
        or exact and (info.st_size, info.st_mtime_ns) != (original.size, original.modified)
    ):
        raise ValueError(f"Manager original frontdoor changed before publication: {path}")


def _launcher_state(path: Path, publication: ModuleType, *, owned: bool = True) -> Any:
    limit = 64 << 10
    try:
        links = path.lstat().st_nlink
    except FileNotFoundError:
        return publication.state_path(path, owned=owned, max_bytes=limit)
    if links == 1:
        return publication.state_path(path, owned=owned, max_bytes=limit)
    publication._plain_parents(path)
    named = path.lstat()
    if not stat.S_ISREG(named.st_mode) or getattr(named, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Manager linked launcher is not an ordinary file: {path}")
    fd = os.open(
        path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0),
    )
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(fd)
        if not os.path.samestat(named, before) or not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Manager linked launcher changed before reading: {path}")
        if owned:
            if sys.platform == "win32":
                same_owner = bool(publication._windows_owned(fd))
            else:
                same_owner = before.st_uid == os.getuid()
            if not same_owner:
                raise ValueError(f"Manager linked launcher belongs to another principal: {path}")
        body = stream.read(limit + 1)
        for observed in (os.fstat(fd), path.lstat()):
            if not os.path.samestat(before, observed) or (before.st_size, before.st_mtime_ns, before.st_nlink) != (
                observed.st_size, observed.st_mtime_ns, observed.st_nlink,
            ):
                raise ValueError(f"Manager linked launcher changed during reading: {path}")
    if len(body) > limit or len(body) != before.st_size:
        raise ValueError(f"Manager linked launcher exceeded its proof bound: {path}")
    return publication.PhysicalState(
        before.st_dev, before.st_ino, before.st_mode, before.st_size, before.st_mtime_ns,
        hashlib.sha256(body).hexdigest(),
    )


def _validate_backup(path: Path, original: Any, links: int, publication: ModuleType) -> None:
    _check_link(path, original, links=links)
    actual = _launcher_state(path, publication, owned=False)
    if os.name == "nt" and actual is not None:
        # Windows synthesizes execute bits from the name of the retained copy.
        original = type(original)(**{**asdict(original), "mode": original.mode & ~0o111})
        actual = type(actual)(**{**asdict(actual), "mode": actual.mode & ~0o111})
    if actual != original:
        raise ValueError(f"Manager launcher backup preimage changed: {path}")


def _load_journal(path: Path, publication: ModuleType) -> tuple[Any, dict[str, Any]]:
    journal = _journal(path)
    state = publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT)
    if state is None:
        return None, {}
    try:
        record = json.loads(publication.CopyPublication._bytes(journal, state), object_pairs_hook=publication._pairs)
    except RecursionError as error:
        raise ValueError(f"Invalid Manager frontdoor rollback record: {journal}") from error
    if (
        not isinstance(record, dict)
        or set(record) - {"selectors", "generation", "root", "replacement", "context", "transaction", "project_attempt",
                          "cutover_route", "strategy", "links"}
        != {"schema", "target", "backup", "original"}
        or record["schema"] != _ESCROW_SCHEMA
        or "project_attempt" in record and (
            not isinstance(record["project_attempt"], str) or re.fullmatch(r"[0-9a-f]{32}", record["project_attempt"]) is None
        )
        or not isinstance(record["target"], str) or Path(record["target"]) != path
        or "transaction" in record and (
            not isinstance(record["transaction"], str)
            or re.fullmatch(r"(?:manager-selection-[a-zA-Z0-9_-]+|legacy-[0-9a-f]{64})", record["transaction"]) is None
        )
        or (record["backup"] is None) != (record["original"] is None)
        or "strategy" in record and (
            record["strategy"] != "rename" or type(record.get("links")) is not int
            or record["links"] < (1 if record["backup"] is not None else 0)
        )
        or record["backup"] is not None and (
            not isinstance(record["backup"], str)
            or re.fullmatch(re.escape(f".{path.name}.") + r"[0-9a-f]{32}\.rollback", record["backup"]) is None
        )
    ):
        raise ValueError(f"Invalid Manager frontdoor rollback record: {journal}")
    return state, record


def _retire_backup(
    path: Path, publication: ModuleType, *, root: Path | None, settled: bool,
    resume: Callable[[Path, dict[str, Any], bool], None] | None = None,
    project_attempt: str | None = None, keep_journal: bool = False,
) -> None:
    journal = _journal(path)
    state, record = _load_journal(path, publication)
    if state is None:
        return
    if "root" in record and (root is None or record["root"] != str(root)):
        raise ValueError(f"Manager launcher journal belongs to another installation: {path}")
    if record.get("project_attempt") != project_attempt:
        raise ValueError(f"Manager launcher journal belongs to another publication attempt: {path}")
    if record["backup"] is None:
        live = publication.state_path(path)
        if not settled and live is None and _resume_unreplaced(path, root, record, publication, resume):
            return
        if not settled and live is not None:
            disposition = _selector_disposition(path, root, record, publication)
            if disposition == "resume":
                if resume is None:
                    raise ValueError("An active Manager cutover requires its publication owner")
                resume(path, record, True)
                return
            if disposition == "rollback":
                if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
                    raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
                path.unlink()
        if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
            raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
        if not keep_journal:
            journal.unlink()
        return
    if record.get("strategy") == "rename":
        _retire_rename_backup(
            path, journal, state, record, publication, root=root,
            settled=settled, resume=resume, keep_journal=keep_journal,
        )
        return
    backup = path.with_name(record["backup"])
    original = publication.PhysicalState.parse(record["original"])
    try:
        info = backup.lstat()
    except FileNotFoundError:
        if publication.state_path(path, owned=False) != original:
            disposition = _selector_disposition(path, root, record, publication)
            if disposition == "resume" and resume is not None:
                resume(path, record, True)
                return
            if disposition != "commit":
                raise ValueError(f"Manager launcher backup is missing; rollback evidence preserved: {path}")
    else:
        restore = False
        if info.st_nlink == 2:
            # An interrupted publisher may not yet have replaced the live name.
            _check_link(path, original, links=2, exact=False)
            _check_link(backup, original, links=2, exact=False)
            if not settled and _resume_unreplaced(path, root, record, publication, resume):
                return
        else:
            _check_link(backup, original, links=1, exact=not settled)
            if not settled:
                if publication.state_path(backup, owned=False) != original:
                    raise ValueError(f"Manager frontdoor rollback preimage changed: {backup}")
                disposition = _selector_disposition(path, root, record, publication)
                if disposition == "resume":
                    if resume is None:
                        raise ValueError("An active Manager cutover requires its publication owner")
                    resume(path, record, True)
                    return
                restore = disposition == "rollback"
        if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
            raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
        if restore:
            publication.replace_selector(backup, path)
            if publication.state_path(path, owned=False) != original:
                raise RuntimeError(f"Manager restored frontdoor changed: {path}")
        else:
            backup.unlink()
    if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
        raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
    if not keep_journal:
        journal.unlink()


def _retire_rename_backup(
    path: Path, journal: Path, state: Any, record: dict[str, Any], publication: ModuleType, *,
    root: Path | None, settled: bool, resume: Callable[[Path, dict[str, Any], bool], None] | None, keep_journal: bool,
) -> None:
    backup = path.with_name(record["backup"])
    original = publication.PhysicalState.parse(record["original"])
    live = _launcher_state(path, publication, owned=False)
    if not os.path.lexists(backup):
        if live == original or "replacement" not in record and live is not None and (
            live.device, live.inode
        ) == (original.device, original.inode):
            if not settled and _resume_unreplaced(path, root, record, publication, resume):
                return
        elif _selector_disposition(path, root, record, publication) != "commit":
            raise ValueError(f"Manager launcher backup is missing; rollback evidence preserved: {path}")
    else:
        _validate_backup(backup, original, record["links"], publication)
        disposition = "commit" if settled else _selector_disposition(
            path, root, record, publication, unpublished=live is None,
        )
        if disposition == "resume":
            if resume is None:
                raise ValueError("An active Manager cutover requires its publication owner")
            resume(path, record, live is not None)
            return
        if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
            raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
        if disposition == "rollback":
            publication.replace_selector(backup, path)
            if _launcher_state(path, publication, owned=False) != original:
                raise RuntimeError(f"Manager restored frontdoor changed: {path}")
        else:
            backup.unlink()
    if publication.state_path(journal, private=True, max_bytes=_ESCROW_LIMIT) != state:
        raise ValueError(f"Manager frontdoor rollback record changed: {journal}")
    if not keep_journal:
        journal.unlink()


def _resume_unreplaced(
    path: Path, root: Path | None, record: dict[str, Any], publication: ModuleType,
    resume: Callable[[Path, dict[str, Any], bool], None] | None,
) -> bool:
    if "cutover_route" not in record:
        return False
    generation = record.get("generation")
    if root is None or record.get("root") != str(root) or not isinstance(generation, str):
        raise ValueError("Manager cutover intention is not bound to this installation")
    if not _resume_cutover(root, generation, record, publication):
        return False
    if resume is None:
        raise ValueError("An active Manager cutover requires its publication owner")
    resume(path, record, False)
    return True


def _route_state(root: Path, publication: ModuleType) -> Any:
    from zdd import routing
    from .mux_daemon_cutover import routing_dir

    path = routing.routing_table_path(routing_dir(root))
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return publication.state_path(path)


class _UnreadyCutover(ValueError):
    def __init__(self, endpoint: Endpoint | None, table: dict[str, Any], state: Any) -> None:
        super().__init__("The incoming Manager route exists but its serving custody is unconfirmed")
        self.endpoint, self.table, self.state = endpoint, table, state


def _resume_cutover(root: Path, generation: str, record: dict[str, Any], publication: ModuleType) -> bool:
    if "cutover_route" not in record:
        return False
    from zdd import process_exit, routing
    from . import mux_serving_observation
    from .mux_daemon_cutover import routing_dir

    before = record["cutover_route"]
    before = publication.PhysicalState.parse(before) if before is not None else None
    current = _route_state(root, publication)
    table = routing.read_table(routing_dir(root), strict=True) or {}
    active = table.get("active")
    candidate = table.get("previous") if active is None else active
    if isinstance(candidate, dict) and candidate.get("version") == generation:
        endpoint = routing.Endpoint.from_dict(candidate)
        if active is not None:
            try:
                ready = mux_serving_observation.observe(root) == {"state": "ready", "generation": generation}
            except mux_serving_observation.ServingObservationError:
                ready = False
            if ready and _route_state(root, publication) == current:
                return True
        if (
            endpoint is not None and endpoint.bind == "127.0.0.1"
            and endpoint.pid is not None and endpoint.pid > 0 and endpoint.process_start_time
            and process_exit.observe_original_exit(endpoint.pid, endpoint.process_start_time) is True
            and _route_state(root, publication) == current
        ):
            return False
        raise _UnreadyCutover(endpoint if active is not None and current != before else None, table, current)
    if current != before or _route_state(root, publication) != current:
        raise ValueError("Manager cutover routing changed; rollback evidence preserved")
    return False


def _settle_unready_cutover(
    root: Path, refused: _UnreadyCutover, publication: ModuleType, authorize: Callable[[], None],
) -> bool:
    from zdd import breadcrumb, routing
    from . import mux_daemon_cutover, mux_footprint_handoff, mux_serving_observation

    endpoint = refused.endpoint
    if endpoint is None or endpoint.version is None:
        return False
    try:
        lease = mux_daemon_cutover._acquire_cutover_lock(root, timeout_s=1.0)
    except OSError:
        return False
    try:
        directory = mux_daemon_cutover.routing_dir(root)
        pending = breadcrumb.breadcrumb_path(directory)

        def still_owned() -> bool:
            return (
                routing.read_table(directory, strict=True) == refused.table
                and _route_state(root, publication) == refused.state
            )

        if not still_owned():
            return False
        health = mux_serving_observation.probe_publication_health(root, refused.table)
        if health == "ready":
            if os.path.lexists(pending) and not mux_footprint_handoff.archive_ready_publication(
                root, endpoint, refused.table, publication, still_owned=still_owned, authorize=authorize,
            ):
                raise ValueError("Manager is serving; retained cutover custody requires reconciliation")
            return still_owned()
        if health != "unresponsive" or os.path.lexists(pending):
            return False

        def can_stop() -> bool:
            return (
                not os.path.lexists(pending) and still_owned()
                and mux_serving_observation.probe_publication_health(root, refused.table) == "unresponsive"
                and not os.path.lexists(pending) and still_owned()
            )

        return mux_footprint_handoff.stop_unready_publication_daemon(
            root, endpoint, can_stop=can_stop, authorize=authorize,
        )
    finally:
        lease.release()


def _selector_disposition(
    path: Path, root: Path | None, record: dict[str, Any], publication: ModuleType, *, unpublished: bool = False,
) -> Disposition:
    return selector_disposition(
        path, root, record, publication, unpublished=unpublished, resume_cutover=_resume_cutover,
    )


def _transaction_binding(record: dict[str, Any]) -> str | None:
    anchor = record.get("transaction") or record.get("context")
    if isinstance(anchor, str):
        return anchor
    if "selectors" not in record:
        return None
    original = [record["selectors"], record.get("cutover_route")]
    return "legacy-" + hashlib.sha256(json.dumps(original, sort_keys=True).encode()).hexdigest()


class FrontdoorTransaction:
    """Keep the original file identities until selection settles under target leases."""

    def __init__(
        self, publication: ModuleType, root: Path | None = None, generation: str | None = None, *,
        project_attempt: str | None = None, begin_effects: Callable[[], None] | None = None,
    ) -> None:
        self.publication = publication
        self.root, self.generation = root, generation
        self.project_attempt = project_attempt
        self.reconciled: set[Path] = set()
        self.selection_context: Path | None = None
        self.transaction_binding: str | None = None
        self.created: dict[Path, Any] = {}
        self.originals: dict[Path, tuple[Path, Any] | None] = {}
        self.moved: set[Path] = set()
        self.admitted: dict[Path, bytes | None] = {}
        self.resumed = False
        self.cutover_route: dict[str, Any] = {}
        self.selector_unsettled = False
        self.effects_possible = False
        self.begin_effects = begin_effects

    def mark_effects(self) -> None:
        if not self.effects_possible:
            if self.begin_effects is not None:
                self.begin_effects()
            self.effects_possible = True

    def admit_incumbents(self, evidence: dict[Path, bytes | None] | None) -> None:
        self.admitted = dict(evidence or {})

    def has_rollback(self, targets: list[Path]) -> bool:
        return any(os.path.lexists(_journal(path)) for path in targets)

    def bind_selection(self, context: Path) -> None:
        self.selection_context = context

    def reconcile(
        self, targets: list[Path], *, cold_takeover: Callable[[_UnreadyCutover], bool] | None = None,
    ) -> None:
        for path in targets:
            if path in self.created:
                continue
            try:
                self._reconcile_target(path)
            except _UnreadyCutover as refused:
                if cold_takeover is None or not cold_takeover(refused):
                    raise
                self._reconcile_target(path)

    def _reconcile_target(self, path: Path) -> None:
        if os.path.lexists(_journal(path)):
            self.mark_effects()
        _retire_backup(
            path, self.publication, root=self.root, settled=False, resume=self._resume,
            project_attempt=self.project_attempt, keep_journal=self.project_attempt is not None,
        )
        if self.project_attempt is not None and path not in self.originals and os.path.lexists(_journal(path)):
            self.reconciled.add(path)

    def _resume(self, path: Path, record: dict[str, Any], installed: bool) -> None:
        if self.generation is None:
            self.generation = record["generation"]
        if self.generation != record["generation"]:
            raise ValueError("Settle the still-serving Manager generation before replacing it")
        binding = _transaction_binding(record)
        if self.transaction_binding is not None and binding != self.transaction_binding:
            raise ValueError("Manager resume journals name different publication transactions")
        self.transaction_binding = binding
        if installed:
            self.created[path] = self.publication.PhysicalState.parse(record["replacement"])
        self.originals[path] = (
            (path.with_name(record["backup"]), self.publication.PhysicalState.parse(record["original"]))
            if record["backup"] is not None else None
        )
        self.cutover_route = {"cutover_route": record["cutover_route"]}
        self.resumed = True

    def before_cutover(self) -> None:
        if self.root is not None and not self.resumed:
            state = _route_state(self.root, self.publication)
            self.cutover_route = {"cutover_route": asdict(state) if state is not None else None}
            for path in self.originals:
                self._bind_replacement(path, None)

    def mark_selector_unsettled(self) -> None:
        self.selector_unsettled = True

    def verify_resume(self) -> None:
        if self.resumed and (
            self.root is None or self.generation is None
            or not _resume_cutover(self.root, self.generation, self.cutover_route, self.publication)
        ):
            raise ValueError("The resumed Manager publication no longer has its incoming route")

    def record_replacement(self, path: Path, replacement: Any) -> None:
        self._bind_replacement(path, replacement)

    def _bind_replacement(self, path: Path, replacement: Any) -> None:
        if self.root is None or self.generation is None:
            return
        before, record = _load_journal(path, self.publication)
        if before is None:
            raise ValueError(f"Manager frontdoor rollback record disappeared: {path}")
        if path in self.created and record.get("context") == (
            self.selection_context.parent.name if self.selection_context is not None else None
        ):
            return
        selectors = {name: self.publication.state_path(self.root / name) for name in SELECTORS}
        record.update(
            root=str(self.root), generation=self.generation,
            selectors={name: asdict(state) if state is not None else None for name, state in selectors.items()},
            **self.cutover_route,
        )
        if replacement is not None:
            record["replacement"] = asdict(replacement)
        if self.selection_context is not None:
            record["context"] = self.selection_context.parent.name
        self.transaction_binding = self.transaction_binding or _transaction_binding(record)
        if self.transaction_binding is not None:
            record["transaction"] = self.transaction_binding
        _write_journal(path, record, self.publication, before)
        if replacement is not None and path not in self.created and record.get("strategy") == "rename":
            saved = self.originals[path]
            if saved is not None:
                backup, original = saved
                self.moved.add(path)
                if not os.path.lexists(backup):
                    _validate_backup(path, original, record["links"], self.publication)
                    self.publication._publish_receipt(path, backup)
                _validate_backup(backup, original, record["links"], self.publication)
                if self.publication.state_path(path) is not None:
                    raise ValueError(f"Manager launcher path changed after retaining its original: {path}")

    def _original(self, path: Path) -> Any:
        expected = self.admitted.get(path)
        original = _launcher_state(path, self.publication, owned=os.name != "nt" or expected is None)
        if path in self.admitted:
            identity = original.digest if original is not None else None
            if identity != (hashlib.sha256(expected).hexdigest() if expected is not None else None):
                raise ValueError(f"Manager verified incumbent changed before publication: {path}")
        elif original is not None and path.lstat().st_nlink != 1 and not self._proven_linked_original(path, original):
            raise ValueError(f"Manager linked launcher has no verified publication identity: {path}")
        return original

    def _proven_linked_original(self, path: Path, original: Any) -> bool:
        from .self_install import local_bin

        if self.root is None or path.parent != local_bin():
            return False
        proof = self.root / ".manager-frontdoors.json"
        state = self.publication.state_path(proof, private=True, max_bytes=64 << 10)
        if state is None:
            return False
        record = json.loads(self.publication.CopyPublication._bytes(proof, state), object_pairs_hook=self.publication._pairs)
        selector = self.publication.read_selector(self.root / "current-version").strip()
        return (
            isinstance(record, dict) and record.get("schema") == "worktree-manager.frontdoor-publication"
            and record.get("version") == 1 and record.get("root") == str(self.root)
            and record.get("generation") == selector and isinstance(record.get("frontdoors"), dict)
            and record["frontdoors"].get(path.name) == asdict(original)
        )

    def retain(self, path: Path) -> None:
        if path in self.created:
            if self.publication.state_path(path) != self.created[path]:
                raise RuntimeError(f"Manager frontdoor changed before publication retry: {path}")
            return
        if path in self.originals:
            saved = self.originals[path]
            if saved is not None:
                retained_backup, original = saved
                _, record = _load_journal(path, self.publication)
                if record.get("strategy") == "rename":
                    retained = os.path.lexists(retained_backup)
                    _validate_backup(retained_backup if retained else path, original, record["links"], self.publication)
                    if retained and self.publication.state_path(path) is not None:
                        raise ValueError(f"Unexpected Manager frontdoor after retaining its original: {path}")
                else:
                    _check_link(path, original, links=2)
                    _check_link(retained_backup, original, links=2)
            elif self.publication.state_path(path) is not None:
                raise ValueError(f"Unexpected Manager frontdoor before publication: {path}")
            return
        if path in self.reconciled:
            raise ValueError(f"Manager cannot replace a settled journal before recording the attempt outcome: {path}")
        if os.path.lexists(_journal(path)):
            self.mark_effects()
        _retire_backup(path, self.publication, root=self.root, settled=False, project_attempt=self.project_attempt)
        original = self._original(path)
        backup = _reserve_backup(path, original, self.publication, self.root, self.generation, self.project_attempt)
        self.originals[path] = (backup, original) if backup is not None else None
        self.mark_effects()
        if backup is None:
            return
        state, record = _load_journal(path, self.publication)
        if record.get("strategy") != "rename":
            try:
                os.link(path, backup, follow_symlinks=False)
            except OSError as error:
                if error.errno not in {errno.ENOSYS, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV} and (
                    getattr(error, "winerror", None) not in {1, 50, 120}
                ):
                    raise
                _validate_backup(path, original, 1, self.publication)
                if os.path.lexists(backup):
                    raise ValueError(f"Manager launcher backup already exists: {backup}") from error
                record.update(strategy="rename", links=1)
                _write_journal(path, record, self.publication, state)
            else:
                _check_link(path, original, links=2)
                _check_link(backup, original, links=2)

    def recover(self) -> None:
        paths = dict.fromkeys(self.created)
        for path in self.moved:
            saved = self.originals[path]
            if saved is not None and os.path.lexists(saved[0]):
                paths[path] = None
        for path in paths:
            saved = self.originals[path]
            if self.publication.state_path(path) != self.created.get(path):
                raise RuntimeError(f"Manager publication changed during recovery: {path}")
            if saved is not None:
                _, record = _load_journal(path, self.publication)
                _validate_backup(saved[0], saved[1], record.get("links", 1), self.publication)
        for path in paths:
            saved = self.originals[path]
            if saved is None:
                path.unlink()
            else:
                self.publication.replace_selector(saved[0], path)
                if _launcher_state(path, self.publication, owned=False) != saved[1]:
                    raise RuntimeError(f"Manager restored frontdoor changed: {path}")

    def discard(self) -> None:
        for path in dict.fromkeys((*self.originals, *self.reconciled)):
            try:
                _retire_backup(
                    path, self.publication, root=self.root, settled=True, project_attempt=self.project_attempt,
                )
            except (OSError, ValueError) as error:
                if self.project_attempt is not None:
                    raise
                log.warning("Could not release Manager frontdoor rollback file for %s: %s", path, error)

    def settle(self, record: Callable[[str], None], outcome: str) -> None:
        if os.name != "nt":
            directories = {path.parent for path in (*self.originals, *self.reconciled)}
            if self.root is not None:
                directories.add(self.root)
            for path in directories:
                directory = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        record(outcome)


def publish_frontdoor(
    path: Path, body: str, publication: ModuleType, replace: Callable[[Path, Path], None],
    published: dict[Path, Any] | None, retain: Callable[[Path], None] | None,
    record_replacement: Callable[[Path, Any], None] | None = None,
    *, historical: str | None = None,
) -> None:
    if published is not None and path in published:
        existing = published[path]
        acceptable = {hashlib.sha256(text.encode("utf-8")).hexdigest()
                      for text in (body, historical) if text is not None}
        if (publication.state_path(path) != existing
                or existing.digest not in acceptable):
            raise RuntimeError(f"Manager frontdoor changed before publication retry: {path}")
        if record_replacement is not None:
            record_replacement(path, existing)
        return
    stage, stream = open_transaction_stage(path, publication._created_file, publication._plain_parents)
    try:
        with stream:
            stream.write(body.encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        if os.name != "nt":
            stage.chmod(0o755)
        created = publication.state_path(stage)
        if created is None:
            raise RuntimeError(f"Manager command staging disappeared: {path}")
        if retain is not None:
            retain(path)
        if record_replacement is not None:
            record_replacement(path, created)
        try:
            replace(stage, path)
        finally:
            if published is not None and not stage.exists():
                published[path] = created
        if publication.state_path(path) != created:
            raise RuntimeError(f"Manager command changed during publication: {path}")
    finally:
        stage.unlink(missing_ok=True)


def settle_frontdoors(
    frontdoors: FrontdoorTransaction, activate: Callable[[], None],
    finish: Callable[[], None], *, selected: Callable[[], bool], started: Callable[[], bool],
    after_activation: Callable[[Path], object] | None, slot: Path, on_rollback: Callable[[], None] | None = None,
    record_settlement: Callable[[str], None] | None = None,
    rollback_exists: Callable[[], bool] = lambda: False,
) -> None:
    committed = False
    try:
        try:
            activate()
        except BaseException:
            committed = selected()
            raise
        if after_activation is not None and not selected():
            after_activation(slot)
        committed = True
    except Exception:
        if record_settlement is not None and not (
            committed or started() or frontdoors.effects_possible or frontdoors.selector_unsettled or rollback_exists()
        ):
            record_settlement("no-effect")
        raise
    finally:
        if committed:
            discard = record_settlement is None
            try:
                finish()
                if record_settlement is not None:
                    frontdoors.settle(record_settlement, "published")
                    discard = True
            finally:
                if discard:
                    frontdoors.discard()
        elif not (started() or frontdoors.selector_unsettled) and _rollback_frontdoors(
            frontdoors, record_settlement,
        ) and on_rollback:
            on_rollback()


def _rollback_frontdoors(frontdoors: FrontdoorTransaction, record_settlement: Callable[[str], None] | None = None) -> bool:
    root = frontdoors.root
    if root is None or "cutover_route" not in frontdoors.cutover_route:
        frontdoors.recover()
        if record_settlement is None:
            frontdoors.discard()
        return False
    from zdd import breadcrumb, routing
    from . import mux_daemon_cutover

    directory = mux_daemon_cutover.routing_dir(root)
    with ExitStack() as owner:
        try:
            owner.callback(mux_daemon_cutover._acquire_cutover_lock(root, timeout_s=1).release)
            owner.enter_context(routing.routing_lock(directory, deadline=time.monotonic() + 1))
            current = _route_state(root, frontdoors.publication)
            if (
                (asdict(current) if current is not None else None) != frontdoors.cutover_route["cutover_route"]
                or os.path.lexists(breadcrumb.breadcrumb_path(directory))
            ):
                return False
        except (OSError, RuntimeError, ValueError):
            return False
        frontdoors.recover()
        if record_settlement is not None:
            frontdoors.settle(record_settlement, "rolled-back")
        frontdoors.discard()
        return not frontdoors.has_rollback(list(frontdoors.originals))


def settle_pending_manager_publication(
    root: Path, incoming: str | None = None, *, authorize_cold_takeover: Callable[[], None] | None = None,
    recover_generation: str | None = None, project_attempt: str | None = None,
    record_settlement: Callable[[str], None] | None = None, settlement_known: bool = False,
    before_reconcile: Callable[[], None] | None = None,
) -> tuple[str | None, str | None] | None:
    """Settle an attributable older Manager publication before admitting fresh inputs."""
    from . import self_install as owner
    from .self_install_recovery_targets import check_local_journal_bindings, launcher_names, local_pending_targets, restore_committed_frontdoor_proof

    if project_attempt is None:
        if record_settlement is not None or settlement_known:
            raise ValueError("Manager recovery settlement requires a bound publication attempt")
    elif recover_generation is None or (not settlement_known and record_settlement is None):
        raise ValueError("Manager project publication recovery requires an exact settlement owner")
    root = root.resolve()
    targets = [owner.local_bin() / name for name in launcher_names()]
    seed = targets if any(os.path.lexists(_journal(path)) for path in targets) else local_pending_targets(
        root, check_provider_registry_parents,
    )
    if not seed:
        return None
    installer = owner._runtime_installer()
    runtime = installer.runtime
    publication = runtime._runtime_component("versioned_runtime_publication")
    home = Path(os.environ.get("USERPROFILE") or Path.home()).absolute()
    supported = {root, home / ".worktree-manager", home / ".copilot-extensions" / "apps" / "worktree-manager"}
    with publication.target_leases(root, seed):
        bound_root, records = _pending_installation(root, seed, supported, publication)
    if not records or (
        settlement_known and not any(record.get("project_attempt") == project_attempt for record in records.values())
    ):
        return None
    if any(record.get("project_attempt") != project_attempt for record in records.values()) or (
        recover_generation is not None and (
            bound_root != root or any(record.get("generation") != recover_generation for record in records.values())
        )
    ):
        raise ValueError("Manager recovery journals do not belong to the attempted generation or publication")
    pending = FrontdoorTransaction(publication, bound_root, project_attempt=project_attempt)
    with runtime._publication_lease(bound_root):
        extra = local_pending_targets(bound_root, check_provider_registry_parents)
        with publication.target_leases(bound_root, [*targets, *extra]):
            actual_root, all_records = _pending_installation(root, [*targets, *extra], supported, publication)
            if (
                actual_root != bound_root or local_pending_targets(bound_root, check_provider_registry_parents) != extra
                or {path: record for path, record in all_records.items() if path in seed} != records
                or seed != targets and any(path in targets for path in all_records)
            ):
                raise ValueError("Manager launcher journals changed before recovery custody")
            check_local_journal_bindings(bound_root, records, all_records, extra, _transaction_binding)
            if project_attempt is not None and any(
                record.get("project_attempt") != project_attempt or record.get("generation") != recover_generation
                for record in all_records.values()
            ):
                raise ValueError("Manager recovery journals do not belong to the attempted publication")
            if before_reconcile is not None:
                before_reconcile()
            before = runtime.current_version(bound_root, _tolerate_slot_error=True)
            restore_committed_frontdoor_proof(bound_root, targets, all_records, runtime, publication)
            if settlement_known:
                pending.reconciled.update(all_records)
                pending.discard()
                return before, before

            def cold_takeover(refused: _UnreadyCutover) -> bool:
                if authorize_cold_takeover is None or bound_root != root or refused.endpoint is None:
                    return False
                _verified_recovery_slot(runtime, root, refused.endpoint.version)
                return _settle_unready_cutover(root, refused, publication, authorize_cold_takeover)

            pending.reconcile([*targets, *extra], cold_takeover=cold_takeover)
            previous = runtime.current_version(bound_root, _tolerate_slot_error=True)
            if project_attempt is not None and not pending.resumed:
                assert record_settlement is not None
                pending.settle(record_settlement, "reconciled")
                pending.discard()
    if pending.resumed and (bound_root != root or pending.generation != incoming):
        generation = pending.generation
        assert generation is not None
        with runtime.retention_lease(bound_root, generation):
            slot = _verified_recovery_slot(runtime, bound_root, generation)
            payload = slot / "payload" if (slot / "payload").is_dir() else slot
            owner._complete_slot(
                slot, payload, generation, bound_root, previous=previous, was_current=previous == generation,
                reused=True, _resume_required=True, project_attempt=project_attempt, record_settlement=record_settlement,
            )
        previous = generation
    if recover_generation is not None and pending.has_rollback([*targets, *extra]):
        raise ValueError("Manager recovery left frontdoor custody unsettled")
    return (before, previous) if bound_root == root else None


def _pending_installation(
    requested: Path, targets: list[Path], supported: set[Path], publication: ModuleType,
) -> tuple[Path, dict[Path, dict[str, Any]]]:
    records: dict[Path, dict[str, Any]] = {}
    roots: set[Path] = set()
    for path in targets:
        _, record = _load_journal(path, publication)
        if not record:
            continue
        raw_root = record.get("root", str(requested))
        if not isinstance(raw_root, str) or Path(raw_root) not in supported:
            raise ValueError("Manager launcher journal names an unsupported installation root")
        root = Path(raw_root)
        check_provider_registry_parents(root / "current-version")
        if root.resolve(strict=True) != root or not root.is_dir():
            raise ValueError("Manager launcher journal installation is indirect")
        roots.add(root)
        records[path] = record
    if len(roots) > 1:
        raise ValueError("Shared Manager launchers have conflicting rollback owners")
    return next(iter(roots), requested), records


def _verified_recovery_slot(runtime: ModuleType, root: Path, generation: object) -> Path:
    from update_entry import manager_slot_package

    if not isinstance(generation, str):
        raise ValueError("Manager launcher journal has no attributable generation")
    runtime._validate_dev_previous_version(generation)
    slot = Path(runtime.version_dir(root, generation))
    if not runtime.is_complete(root, generation) or manager_slot_package(slot) not in (
        "copilot-extensions-worktree-manager", "uv-application-copilot-extensions-worktree-manager",
    ):
        raise ValueError("The journaled Manager generation is not a verified complete slot")
    return slot


def reap_stranded_cutover_passive(root: Path, slot: Path, mux_daemon_cutover: ModuleType) -> str | None:
    """Run under the caller's install lease; leave the recovery record intact."""
    try:
        try:
            slot.lstat()
        except FileNotFoundError:
            return None
        from zdd import breadcrumb

        record = breadcrumb.read_breadcrumb(mux_daemon_cutover.routing_dir(root))
        result = mux_daemon_cutover._reap_abandoned_passive(root, record)
        if not isinstance(result, dict) or result.get("refused"):
            reason = "native passive custody refused; version slot retained"
        else:
            candidate = (record or {}).get("new_pid")
            if type(candidate) is not int or candidate <= 0:
                return None
            if candidate not in mux_daemon_cutover._iter_mux_daemon_pids():
                return None
            reason = "passive daemon exit unconfirmed; version slot retained"
    except Exception as exc:
        reason = f"native passive recovery unavailable ({type(exc).__name__}); version slot retained"
    log.error(reason)
    return reason
