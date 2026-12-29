"""Durable release and post-settlement cleanup for independently scoped scripts."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .client import DispatchError
from .queue_records import SpawnState
from .spawn_script_body import _parse_script_body_handle, _scope_binding, script_body_verdict

if TYPE_CHECKING:
    from .supervisor import Supervisor

_PENDING = "pending"
_CONTRACT = {"kind": "scoped-script-receipt", "version": 1}
_DETAIL = json.dumps(_CONTRACT, separators=(",", ":"), sort_keys=True)


def _pending(row: dict[str, Any]) -> bool:
    if row.get("conclusion_state") != _PENDING:
        return False
    try:
        data = json.loads(row.get("conclusion_detail", ""))
    except (TypeError, ValueError):
        return False
    return isinstance(data, dict) and all(data.get(k) == v for k, v in _CONTRACT.items())


def _binding(row: dict[str, Any]) -> tuple[Path, dict[str, Any]] | None:
    from .install_paths import install_dir, legacy_install_dir

    handle = row.get("session_handle")
    parsed, scope = _parse_script_body_handle(handle), _scope_binding(handle)
    if parsed is None or scope is None or not parsed[3]:
        return None
    path = Path(parsed[3])
    root = install_dir()
    parent = path.parent.parent
    if (
        scope.get("reservation") != row.get("key") or scope.get("task") != row.get("task_id")
        or scope.get("revision") != row.get("startup_revision") or scope.get("worker") != parsed[0]
    ):
        return None
    if parent != root / "run" / "script-worker-scopes":
        suite = Path.home() / ".copilot-extensions"
        selector = suite / "install-footprint"
        if (root != legacy_install_dir() or os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
                or parent != suite / "apps" / "agent-dispatch" / "run" / "script-worker-scopes"):
            return None
        try:
            marker = selector.lstat()
            if (not stat.S_ISREG(marker.st_mode) or marker.st_size > 8
                    or selector.resolve() != selector
                    or selector.read_bytes() not in {b"legacy", b"legacy\n", b"legacy\r\n"}):
                return None
        except OSError:
            return None
        attempt = json.dumps([row["task_id"], row["key"], row["startup_revision"]])
        if path.parent.name != hashlib.sha256(attempt.encode()).hexdigest()[:32]:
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
    from .script_scope_worker import launch_failed, verdict

    try:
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
    except (DispatchError, httpx.TransportError):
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


def retry_scoped_cleanup(owner: Supervisor, row: dict[str, Any]) -> None:
    binding = _binding(row)
    if binding is None or not _pending(row):
        return
    path, scope = binding
    from .script_scope_worker import _FAILED, verdict

    evidence = (path, path.parent / "started.json", path.parent / _FAILED)
    if any(os.path.lexists(p) for p in evidence):
        if verdict(path, scope) != "gone":
            return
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


def settle_scoped(
    owner: Supervisor, row: dict[str, Any], *, detail: str, release_requested: bool = False,
    unclaimed: bool = False,
) -> bool:
    if _binding(row) is None or (
        script_body_verdict(row["session_handle"], 0, None, lambda *_: "unknown") != "gone"
    ):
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
