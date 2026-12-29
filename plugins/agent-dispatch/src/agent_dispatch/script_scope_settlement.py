"""Durable release and post-settlement cleanup for independently scoped scripts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from bisect import bisect_right
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .client import DispatchError
from .queue_records import SpawnState
from .spawn_script_body import (
    _handle_digest,
    _parse_script_body_handle,
    _scope_binding,
    script_body_verdict,
)

if TYPE_CHECKING:
    from .supervisor import Supervisor

_PENDING = "pending"
_CONTRACT = {"kind": "scoped-script-receipt", "version": 1}
_DETAIL = json.dumps(_CONTRACT, separators=(",", ":"), sort_keys=True)
_RETIRING_PREFIX = ".retiring-"
_INVENTORY_SECONDS = 15.0
_PROBE_SECONDS = 2.0


def _pending(row: dict[str, Any]) -> bool:
    if row.get("conclusion_state") != _PENDING:
        return False
    try:
        data = json.loads(row.get("conclusion_detail", ""))
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and all(data.get(k) == v for k, v in _CONTRACT.items())


def _scope_roots() -> tuple[Path, ...]:
    from .install_paths import install_dir, legacy_install_dir

    root = install_dir()
    current = root / "run" / "script-worker-scopes"
    if root == legacy_install_dir() and not os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        suite = Path.home() / ".copilot-extensions"
        selector = suite / "install-footprint"
        try:
            marker = selector.lstat()
            if (stat.S_ISREG(marker.st_mode) and marker.st_size <= 8
                    and selector.resolve() == selector
                    and selector.read_bytes() in {b"legacy", b"legacy\n", b"legacy\r\n"}):
                return current, suite / "apps" / "agent-dispatch" / "run" / "script-worker-scopes"
        except OSError:
            pass
    return (current,)


def _expected_scope(path: Path, scope: dict[str, Any]) -> bool:
    attempt = json.dumps([scope.get("task"), scope.get("reservation"), scope.get("revision")])
    return path.parent.name == hashlib.sha256(attempt.encode()).hexdigest()[:32]


def _binding(row: dict[str, Any]) -> tuple[Path, dict[str, Any]] | None:
    handle = row.get("session_handle")
    parsed, scope = _parse_script_body_handle(handle), _scope_binding(handle)
    if parsed is None or scope is None or not parsed[3]:
        return None
    path = Path(parsed[3])
    parent = path.parent.parent
    if (
        scope.get("reservation") != row.get("key") or scope.get("task") != row.get("task_id")
        or scope.get("revision") != row.get("startup_revision") or scope.get("worker") != parsed[0]
    ):
        return None
    roots = _scope_roots()
    if parent not in roots or (parent != roots[0] and not _expected_scope(path, scope)):
        return None
    return path, scope


def is_scoped(row: dict[str, Any]) -> bool:
    return _scope_binding(row.get("session_handle")) is not None


def complete_proved_script_startup(owner: Supervisor, row: dict[str, Any]) -> dict[str, Any]:
    if (
        row.get("state") not in {SpawnState.SPAWNED, SpawnState.RELEASING}
        or row.get("startup_complete") is True or row.get("startup_fenced") is True
    ):
        return row
    binding = _binding(row)
    if binding is None:
        return row
    path, scope = binding
    from .script_scope_worker import (
        abandoned_preparation,
        clear_scope_preparation,
        launch_failed,
        record_launch_failure,
        verdict,
    )

    try:
        if abandoned_preparation(path) == scope:
            if not launch_failed(path, scope):
                record_launch_failure(path, scope)
            clear_scope_preparation(path)
        if launch_failed(path, scope):
            return owner.client.request_spawn_release(
                row["key"], detail="scoped script process was not created",
                finished_startup_revision=row["startup_revision"],
            )
        if verdict(path, scope) in {"live", "gone"}:
            return owner.client.record_spawn(
                row["key"], session_handle=row["session_handle"], startup_complete=True,
                startup_revision=row["startup_revision"],
            )
    except (OSError, ValueError, RuntimeError, DispatchError, httpx.TransportError):
        pass
    return row


def _retire_receipt(path: Path, scope: dict[str, Any]) -> bool:
    from .script_scope_worker import _FAILED, _directory, launch_failed, sync_scope_dir, verdict

    receipt = path.parent / "started.json"
    try:
        parent = path.parent.parent
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != getattr(os, "getuid", lambda: -1)()
                or parent.resolve(strict=True) != parent):
            return False
        if launch_failed(path, scope):
            receipt = path.parent / _FAILED
        if os.path.lexists(receipt):
            folder = _directory(path)
            if verdict(path, scope) != "gone":
                return False
            receipt_id = receipt.lstat()
            staged = []
            for entry in folder.iterdir():
                if entry in {path, receipt}:
                    continue
                prefix = ".failed-" if receipt.name == _FAILED else ".started-"
                if (not entry.name.startswith(prefix)
                        or not os.path.samestat(entry.lstat(), receipt_id)):
                    return False
                staged.append(entry)
            for entry in staged:
                if not os.path.samestat(entry.lstat(), receipt_id):
                    return False
                entry.unlink()
            sync_scope_dir(folder)
            path.unlink(missing_ok=True)
            sync_scope_dir(folder)
            receipt.unlink()
            folder.rmdir()
        elif not os.path.lexists(path):
            if os.path.lexists(path.parent):
                _directory(path).rmdir()
        else:
            return False
        sync_scope_dir(parent)
        return True
    except (OSError, ValueError):
        return False


def _retire_unpublished(path: Path, scope: dict[str, Any], receipt: Path, marker: Path) -> None:
    from .script_scope_worker import failure_receipt_matches, launch_failed, sync_scope_dir

    parent = marker.parent
    info = parent.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != getattr(os, "getuid", lambda: -1)()
            or parent.resolve(strict=True) != parent):
        return
    if not os.path.lexists(marker):
        if not launch_failed(path, scope):
            return
        os.link(receipt, marker, follow_symlinks=False)
    if not failure_receipt_matches(marker, scope):
        return
    witness = marker.lstat()
    if os.path.lexists(receipt):
        if not os.path.samestat(receipt.lstat(), witness) or not launch_failed(path, scope):
            return
    elif os.path.lexists(path) or os.path.lexists(path.with_name("started.json")):
        return
    # Keep a sibling link across receipt unlink, rmdir, and the final parent sync.
    sync_scope_dir(parent)
    if _retire_receipt(path, scope) and os.path.samestat(marker.lstat(), witness):
        marker.unlink()
        sync_scope_dir(parent)


def _sweep_unpublished_failure(owner: Supervisor, path: Path) -> None:
    from .script_scope_worker import (
        _FAILED,
        _directory,
        _read_receipt,
        abandoned_preparation,
        failure_receipt_matches,
        preparation_path,
    )

    receipt = path.with_name(_FAILED)
    marker = path.parent.parent / f"{_RETIRING_PREFIX}{path.parent.name}.json"
    try:
        if os.path.lexists(path.parent):
            _directory(path)
        prepared = not os.path.lexists(marker) and not os.path.lexists(receipt)
        evidence = marker if os.path.lexists(marker) else receipt
        scope = abandoned_preparation(path) if prepared else _read_receipt(evidence).get("binding")
        if not isinstance(scope, dict):
            return
        task, key = scope.get("task"), scope.get("reservation")
        base, revision = scope.get("publication_base"), scope.get("revision")
        antecedent = scope.get("antecedent_sha256")
        if (
            not isinstance(task, str) or not isinstance(key, str)
            or type(base) is not int or type(revision) is not int or base < 1
            or revision != base + int(antecedent is not None)
            or not _expected_scope(path, scope)
            or scope.get("scope") != f"agent-daemon-{path.parent.name}.scope"
            or (not prepared and not failure_receipt_matches(evidence, scope))
        ):
            return
        row = owner.client.get_reservation(key)
        if row.get("key") != key or row.get("task_id") != task:
            return
        current = row.get("session_handle")
        if current is not None and not isinstance(current, str):
            return
        parsed = _parse_script_body_handle(current)
        bound = parsed is not None and parsed[3] == str(path)
        if bound and not (
            prepared and row.get("state") in SpawnState.RELEASABLE
            and not os.path.lexists(path.parent)
        ):
            return  # The published reservation owns its receipt and cleanup.
        actual = row.get("startup_revision")
        if type(actual) is not int or actual < base:
            return
        if not bound and actual == base and (
            row.get("state") not in SpawnState.RELEASABLE or _handle_digest(current) != antecedent
        ):
            return  # A delayed publication can still commit against the original revision.
        if path.parent.parent in _scope_roots() and owner._matches_pool(owner.client.get(task)):
            if not prepared:
                _retire_unpublished(path, scope, receipt, marker)
            else:
                _retire_unpublished_preparation(path, scope, preparation_path(path))
    except (OSError, ValueError, DispatchError, httpx.TransportError):
        return


def _retire_unpublished_preparation(
    path: Path, scope: dict[str, Any], marker: Path,
) -> None:
    from .script_scope_worker import abandoned_preparation, sync_scope_dir

    witness = marker.lstat()
    if abandoned_preparation(path) != scope:
        return
    folder = path.parent
    if os.path.lexists(folder):
        if any(entry != path for entry in folder.iterdir()):
            return
        if os.path.lexists(path):
            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode) or info.st_uid != witness.st_uid
                or stat.S_IMODE(info.st_mode) != 0o600 or path.resolve(strict=True) != path
            ):
                return
            path.unlink()
            sync_scope_dir(folder)
        folder.rmdir()
    sync_scope_dir(marker.parent)
    if os.path.samestat(marker.lstat(), witness):
        marker.unlink()
        sync_scope_dir(marker.parent)


def _failure_inventory(roots: tuple[Path, ...]) -> list[Path]:
    from .script_scope_worker import _FAILED, _PREPARING

    paths: set[Path] = set()
    for root in roots:
        try:
            paths.update(path.with_name("task.json") for path in root.glob(f"*/{_FAILED}"))
            for prefix in (_RETIRING_PREFIX, _PREPARING):
                paths.update(
                    root / path.stem.removeprefix(prefix) / "task.json"
                    for path in root.glob(f"{prefix}*.json")
                )
        except OSError:
            continue
    return sorted(paths)


def sweep_unpublished(owner: Supervisor) -> None:
    if sys.platform != "linux":
        return
    roots, now = _scope_roots(), time.monotonic()
    cached = owner._scope_failure_inventory
    if cached is None or cached[0] != roots or now >= cached[1]:
        cached = roots, now + _INVENTORY_SECONDS, _failure_inventory(roots)
        owner._scope_failure_inventory = cached
    ordered = cached[2]
    if not ordered:
        owner._scope_failure_scan_after = None
        return
    if now < owner._scope_failure_probe_after:
        return
    owner._scope_failure_probe_after = now + _PROBE_SECONDS
    after = owner._scope_failure_scan_after
    start = bisect_right(ordered, after) % len(ordered) if after is not None else 0
    batch = (ordered[start:] + ordered[:start])[:8]
    for path in batch:
        _sweep_unpublished_failure(owner, path)
    owner._scope_failure_scan_after = batch[-1]


def retry_scoped_cleanup(owner: Supervisor, row: dict[str, Any]) -> None:
    binding = _binding(row)
    if binding is None or not _pending(row):
        return
    path, scope = binding
    try:
        client = owner._conclusion_client
        claim = client.claim_spawn_conclusion_retry(row["key"])
        if not claim.get("claimed"):
            return
        token, current = owner._validated_cleanup_claim(claim)
        if _binding(current) != binding or not _pending(current):
            return
        client.validate_spawn_conclusion_claim(row["key"], token)
        if _retire_receipt(path, scope):
            client.record_spawn_conclusion(
                row["key"], conclusion_state="complete", conclusion_detail=_DETAIL,
                claim_token=token,
            )
    except (DispatchError, httpx.TransportError):
        return


def settle_proved_scoped(
    owner: Supervisor, row: dict[str, Any], *, detail: str, release_requested: bool = False,
    unclaimed: bool = False,
) -> bool:
    """Settle an already observed exit; claimed cleanup revalidates before unlink."""
    if _binding(row) is None:
        return False
    try:
        close = owner.client.fail_spawn if unclaimed else owner.client.settle_spawn
        settled = close(
            row["key"], detail=detail, conclusion_state=_PENDING, conclusion_detail=_DETAIL,
            release_requested=release_requested,
        )
    except (DispatchError, httpx.TransportError):
        return False
    retry_scoped_cleanup(owner, settled)
    return True


def release_scoped(owner: Supervisor, row: dict[str, Any]) -> int:
    if row.get("state") in {SpawnState.FAILED, SpawnState.SETTLED}:
        retry_scoped_cleanup(owner, row)
        return 0
    if row.get("state") == SpawnState.RELEASING:
        row = complete_proved_script_startup(owner, row)
    if (
        row.get("state") != SpawnState.RELEASING or _binding(row) is None
        or (row.get("startup_complete") is not True and row.get("startup_fenced") is not True)
        or script_body_verdict(row["session_handle"], 0, None, lambda *_: "unknown") != "gone"
    ):
        return 0
    try:
        settled = owner.client.retire_spawn(
            row["key"], exact_absence=True, detail="scoped script worker confirmed gone",
            conclusion_state=_PENDING, conclusion_detail=_DETAIL,
        )
    except (DispatchError, httpx.TransportError):
        return 0
    retry_scoped_cleanup(owner, settled)
    return 1
