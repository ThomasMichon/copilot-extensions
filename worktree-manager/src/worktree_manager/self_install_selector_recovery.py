"""Determine a Manager launcher's disposition from retained selector receipts."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any, Literal

from ._windows_paths import extended_path_key, same_extended_path, strip_extended_path

SELECTORS = ("current-version", "last-known-good")
Disposition = Literal["commit", "rollback", "resume"]
_GENERATION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,255}")


class UnsettledInstallationCustodyError(Exception):
    """Installation failed without confirmed cleanup; caller must not continue."""


def is_settled_custody_error(error: BaseException) -> bool:
    """True only for errors that cannot leave unsettled child-process custody behind."""
    return isinstance(error, (ValueError, ImportError, subprocess.CalledProcessError))


def check_settled_custody_error(
    error: Exception, *, custody_entered: bool, raise_errors: bool,
) -> None:
    """Re-raise *error* (wrapping unsettled live-custody failures) unless it is proven settled."""
    if raise_errors:
        raise error
    if not is_settled_custody_error(error):
        if custody_entered:
            raise UnsettledInstallationCustodyError(str(error)) from error
        raise error


def _proven_incumbent_generation(
    root: Path, record: dict[str, Any], publication: ModuleType,
) -> str | None:
    """Return the incumbent generation cryptographically proved by the rollback journal."""
    selectors = record.get("selectors")
    if not isinstance(selectors, dict) or set(selectors) != set(SELECTORS):
        return None
    raw_before = selectors.get("current-version")
    if raw_before is None:
        return None
    try:
        before_current = publication.PhysicalState.parse(raw_before)
    except (TypeError, ValueError):
        return None
    candidates = [root / "current-version"]
    context = record.get("context")
    if isinstance(context, str) and re.fullmatch(r"manager-selection-[a-zA-Z0-9_-]+", context):
        candidates.append(root / ".installer-inputs" / context / "before.0")
    raw_bytes: bytes | None = None
    for candidate in candidates:
        try:
            state = publication.state_path(candidate)
            if state is None or state.digest != before_current.digest or state.size != before_current.size:
                continue
            raw_bytes = publication.CopyPublication._bytes(candidate, state)
            break
        except (OSError, ValueError):
            continue
    if raw_bytes is None:
        return None
    try:
        incumbent = raw_bytes.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    if not incumbent or _GENERATION_RE.fullmatch(incumbent) is None or incumbent.endswith("."):
        return None
    return incumbent


def same_incumbent_route(
    root: Path,
    generation: str,
    record: dict[str, Any],
    publication: ModuleType,
    table: dict[str, Any],
    current: Any,
    route_state: Callable[[Path, ModuleType], Any],
) -> bool:
    """True only when refreshed routing proves live serving custody of the exact incumbent."""
    from zdd import breadcrumb, routing

    from . import mux_serving_observation
    from .mux_daemon_cutover import routing_dir

    directory = routing_dir(root)
    if current is None or os.path.lexists(breadcrumb.breadcrumb_path(directory)):
        return False
    incumbent = _proven_incumbent_generation(root, record, publication)
    if incumbent is None or incumbent == generation:
        return False
    active = table.get("active")
    if not isinstance(active, dict) or active.get("version") != incumbent:
        return False
    endpoint = routing.Endpoint.from_dict(active)
    if (
        endpoint is None
        or endpoint.bind != "127.0.0.1"
        or endpoint.pid is None
        or endpoint.pid <= 0
        or endpoint.generation <= 0
        or not endpoint.process_start_time
    ):
        return False
    previous = table.get("previous")
    if previous is not None and (
        not isinstance(previous, dict)
        or routing.Endpoint.from_dict(previous) is None
        or previous.get("version") != incumbent
    ):
        return False
    try:
        observed = mux_serving_observation.observe(root)
    except mux_serving_observation.ServingObservationError:
        return False
    return (
        observed == {"state": "ready", "generation": incumbent}
        and routing.read_table(directory, strict=True) == table
        and route_state(root, publication) == current
    )


def _extended_windows_path(path: Path) -> Path:
    if os.name != "nt":
        return path
    value = os.path.abspath(path)
    if value.startswith("\\\\?\\"):
        return Path(value)
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def _read_selector_context(
    workspace: Path, publication: ModuleType,
) -> tuple[Path, Path, dict[Path, tuple[Path | None, Any]]]:
    try:
        bound, entries = publication.read_context(workspace / "context.json")
        return workspace, bound, entries
    except publication.PublicationProofError as exc:
        if os.name != "nt" or str(exc) != "Invalid context backup":
            raise
        plain = strip_extended_path(workspace)
        alternate = _extended_windows_path(workspace) if plain == workspace else plain
        if alternate == workspace:
            raise
        bound, entries = publication.read_context(alternate / "context.json")
        return alternate, bound, entries


class SelectorsNotCommitted(ValueError):
    """A read-only check did not establish completed selector publication."""


def selector_disposition(
    path: Path, root: Path | None, record: dict[str, Any], publication: ModuleType, *,
    unpublished: bool, resume_cutover: Callable[[Path, str, dict[str, Any], ModuleType], bool], commit_only: bool = False,
) -> Disposition:
    selectors, generation = record.get("selectors"), record.get("generation")
    if (
        root is None or not same_extended_path(record.get("root"), root) or not isinstance(generation, str)
        or not isinstance(selectors, dict) or set(selectors) != set(SELECTORS)
        or "replacement" not in record
    ):
        raise ValueError(f"Manager frontdoor replacement has no attributable selector outcome: {path}")
    def validate_replacement() -> None:
        replacement = publication.PhysicalState.parse(record["replacement"])
        if publication.state_path(path) != (None if unpublished else replacement):
            raise ValueError(f"Manager frontdoor replacement changed before recovery: {path}")

    if not commit_only:
        validate_replacement()
    before = {name: publication.PhysicalState.parse(value) if value is not None else None
              for name, value in selectors.items()}
    current = {name: publication.state_path(root / name) for name in SELECTORS}
    if current == before:
        if commit_only:
            raise SelectorsNotCommitted()
        return "resume" if resume_cutover(root, generation, record, publication) else "rollback"
    digest = hashlib.sha256((generation + "\n").encode()).hexdigest()
    committed = all(state is not None and state != before[name] and state.digest == digest
                    for name, state in current.items())
    if commit_only and not committed:
        raise SelectorsNotCommitted()
    context = record.get("context")
    if isinstance(context, str) and re.fullmatch(r"manager-selection-[a-zA-Z0-9_-]+", context):
        workspace = root / ".installer-inputs" / context
        try:
            workspace.lstat()
        except FileNotFoundError:
            pass
        else:
            disposition = _recover_selector_receipts(
                root, workspace, before, current, digest, publication,
                lambda: resume_cutover(root, generation, record, publication),
                commit_only=commit_only,
            )
            if commit_only:
                validate_replacement()
            return disposition
    if "context" not in record and committed:
        if commit_only:
            validate_replacement()
        return "commit"
    raise ValueError(f"Manager selector outcome is ambiguous; frontdoor rollback preserved: {path}")


def _recover_selector_receipts(
    root: Path, workspace: Path, before: dict[str, Any], current: dict[str, Any], digest: str,
    publication: ModuleType, resume_cutover: Callable[[], bool], *, commit_only: bool,
) -> Disposition:
    context_workspace, bound, entries = _read_selector_context(workspace, publication)
    if extended_path_key(bound) != extended_path_key(root):
        raise ValueError("Manager selector recovery context changed")
    paths = {name: bound / name for name in SELECTORS}
    if set(entries) != set(paths.values()):
        raise ValueError("Manager selector recovery context changed")
    for name, target in paths.items():
        backup, state = entries[target]
        original = before[name]
        if (state is None) != (original is None) or (
            original is not None and (
                backup is None
                or extended_path_key(backup) != extended_path_key(context_workspace / f"before.{SELECTORS.index(name)}")
                or state.digest != original.digest or state.size != original.size
            )
        ):
            raise ValueError("Manager selector preimage differs from its rollback context")
    receipts = sorted(path for path in context_workspace.glob("*.jsonl") if re.fullmatch(
        r"(?:forward\.\d+|recovery\.\d+|frontdoor-recovery\.[0-9a-f]{32})\.jsonl", path.name,
    ))
    if not receipts or len(receipts) > 64:
        raise ValueError("Manager selector outcome is ambiguous; retained receipt scope is unavailable")
    forward: dict[Path, list[Any]] = {}
    proofs = publication._proofs(
        receipts, bound, entries, [[str(path), digest] for path in paths.values()],
        recovery_only=True, selector_proofs=forward,
    )
    for path in receipts:
        if not path.name.startswith("forward."):
            continue
        records = publication._read_json(path, lines=True, recovery_only=True)
        if records[-1].get("kind") == "finish" and records[-1].get("outcome") == "success":
            written = publication.read_receipt(path, bound, set(entries))
            if all(current[name] is not None and current[name].digest == digest
                   and current[name] in written.get(target, ()) for name, target in paths.items()):
                return "commit"
    if commit_only:
        raise SelectorsNotCommitted()
    baseline = {}
    for name, target in paths.items():
        old, live = before[name], current[name]
        if live == old or (
            live is not None and old is not None and live.digest == old.digest
            and live in proofs.get(target, ()) and live not in forward.get(target, ())
        ):
            baseline[target] = live
        elif live in forward.get(target, ()):
            baseline[target] = old
        else:
            raise ValueError(f"Manager selector outcome is ambiguous; unattributed selector preserved: {target}")
    if resume_cutover():
        return "resume"
    output = context_workspace / f"frontdoor-recovery.{uuid.uuid4().hex}.jsonl"
    if publication._recover_uncontested_locked(bound, entries, proofs, output, baseline, selector_proofs=forward):
        raise ValueError("Manager selector outcome changed during recovery")
    return "rollback"
