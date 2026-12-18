"""Strict local inventory and persistence fence for detached-waiter claims."""

from __future__ import annotations

import re
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from pathlib import Path

import yaml

from . import allocation_link_discovery, installer, tracking
from . import config as cfg
from .tracking_claims import ResourceClaim

_WAITER_REF = re.compile(r"[a-f0-9]{32}:[1-9][0-9]{0,18}")
_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
_expected: ContextVar[tuple[Path, str] | None] = ContextVar("exact_task_claim_owner", default=None)


def is_waiter_ref(ref: object) -> bool:
    return isinstance(ref, str) and _WAITER_REF.fullmatch(ref) is not None


def _check_path(path: Path, *, directory: bool) -> None:
    info = path.lstat()
    kind_ok = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if (
        not kind_ok
        or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        or path.resolve(strict=True) != path.absolute()
    ):
        raise ValueError("unexpected task-claim ledger redirection or type")


def _project_status() -> tuple[set[str], frozenset[str]]:
    return (
        allocation_link_discovery.registered_projects(),
        frozenset(installer.read_projects_registry(strict=True)["projects"]),
    )


def matching(
    ref: str,
) -> list[tuple[Path, str, tracking.WorktreeRecord, ResourceClaim]]:
    """Absence is authoritative only for a registered, uninitialized project."""
    projects, adopted = _project_status()
    if not projects or not adopted.issubset(projects):
        raise ValueError("no local project registry available")
    matches = []
    for project in sorted(projects):
        root = cfg.tracking_dir(project)
        try:
            _check_path(root.parent, directory=True)
        except FileNotFoundError:
            if project not in adopted and root.parent.absolute() == root.parent.resolve():
                continue
            raise
        _check_path(root, directory=True)
        context = None
        for path in sorted(root.iterdir()):
            if path.suffix.casefold() != ".yaml":
                continue
            _check_path(path, directory=False)
            try:
                record = tracking.load_record(path, copy_result=False, reporting_context=context)
            except (KeyError, TypeError, OverflowError, yaml.YAMLError) as error:
                raise ValueError("invalid task-claim ledger record") from error
            context = record._reporting_context
            if record.repo != project or record.worktree_id != path.stem:
                raise ValueError("task-claim ledger record identity is ambiguous")
            for claim in record.resources:
                if claim.metadata_opaque:
                    raise ValueError("opaque resource claim metadata")
                if claim.kind == "task" and claim.ref == ref:
                    matches.append((path, project, record, claim))
    if (projects, adopted) != _project_status():
        raise ValueError("project registry changed during task-claim inventory")
    return matches


@contextmanager
def require_unique_on_save(path: Path, ref: str) -> Iterator[None]:
    token = _expected.set((path.absolute(), ref))
    try:
        yield
    finally:
        _expected.reset(token)


def _inventory_keys(record: tracking.WorktreeRecord | None) -> set[tuple[str, str, str | None]]:
    return {
        (claim.ref, claim.state, claim.claim_nonce)
        for claim in record.resources if claim.kind == "task" and is_waiter_ref(claim.ref)
    } if record is not None else set()


@contextmanager
def save_guard(
    record: tracking.WorktreeRecord, current: tracking.WorktreeRecord | None, path: Path,
) -> Iterator[None]:
    expected = _expected.get()
    ref = expected[1] if expected and expected[0] == path.absolute() else None
    if ref is None and _inventory_keys(record) == _inventory_keys(current):
        yield
        return
    # All actual additions, moves and disposition changes share this fence,
    # including writes made by claim handoff rather than the claims CLI.
    with ExitStack() as stack:
        try:
            stack.enter_context(tracking._RecordLock(
                cfg.install_dir() / "task-generation-claims", require_sidecar=True,
            ))
        except OSError as error:
            raise ValueError("local task-claim inventory is busy or unavailable") from error
        if ref is not None:
            from .resident_recovery import require_fenced_claim_writer

            require_fenced_claim_writer()
            try:
                matches = matching(ref)
            except (OSError, ValueError) as error:
                raise ValueError("complete local task-claim inventory is unavailable") from error
            if len(matches) != 1 or matches[0][0].absolute() != path.absolute():
                raise ValueError("exact task claim has no unique local owner")
        yield
