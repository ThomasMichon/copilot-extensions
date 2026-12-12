"""Bidirectional Terminal Control API (``terminal-control-v1``) for ``status-monitor``.

Exposes a pluggable :class:`TerminalBackend` protocol (with a headless
:class:`WezTermCliBackend` wrapping ``wezterm cli``) over the resident
``status-monitor`` authenticated JSON-line control plane so agents,
``context-handoff``, and ``worktree-manager`` can inspect and manage live
terminal tabs/panes without terminal-specific coupling.
"""

from __future__ import annotations

import json
import math
import socket
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .handoff_prompt_receipt_control import unique_object
from .terminal_control_state import TerminalControlStateStore
from .terminal_control_wezterm import (
    DEFAULT_COMMAND_TIMEOUT_S as DEFAULT_COMMAND_TIMEOUT_S,
    ENV_WEZTERM_BIN as ENV_WEZTERM_BIN,
    SubprocessRunner as SubprocessRunner,
    TerminalBackend as TerminalBackend,
    TerminalControlError as TerminalControlError,
    TerminalPane as TerminalPane,
    WezTermCliBackend as WezTermCliBackend,
    _opt_int,
    discover_wezterm_binary as discover_wezterm_binary,
    infer_machine_tag as infer_machine_tag,
    infer_worktree_id as infer_worktree_id,
    normalize_pane_cwd as normalize_pane_cwd,
)

if TYPE_CHECKING:
    from .status_monitor_cutover import ControlServer

CONTRACT_VERSION = 1
CAPABILITY = "terminal-control-v1"
ACTION = "terminal-control"
POINT_ACTIONS = frozenset({ACTION})
ACTIONS = POINT_ACTIONS
FRAME_BYTES = 256 * 1024
MAX_ARGV_LEN = 128
MAX_TITLE_LEN = 256

SUPPORTED_OPS = frozenset({"capabilities", "list", "open", "focus", "close", "set_title"})

_LIST_FIELDS = frozenset({"contract_version", "op", "worktree_id", "workspace", "window_id"})
_CAPABILITIES_FIELDS = frozenset({"contract_version", "op"})
_OPEN_FIELDS = frozenset({
    "contract_version",
    "op",
    "argv",
    "cwd",
    "window_id",
    "new_window",
    "workspace",
    "tab_title",
    "worktree_id",
    "operation_key",
    "timeout_s",
})
_OPEN_RECEIPT_TTL_S = 300.0
_MAX_OPEN_RECEIPTS = 256
_TARGET_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id"})
_SET_TITLE_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id", "title"})


def error_envelope(code: str, message: str) -> dict[str, Any]:
    """Build a structured ``terminal-control-v1`` error payload."""
    return {
        "ok": False,
        "contract_version": CONTRACT_VERSION,
        "error": {"code": code, "message": message},
    }


def decode_request(raw: bytes, action: str) -> dict[str, Any]:
    """Strictly validate one authenticated JSON-line ``terminal-control`` request."""
    if action not in ACTIONS:
        raise TerminalControlError("invalid terminal-control action")
    if len(raw) > FRAME_BYTES or not raw.endswith(b"\n"):
        raise TerminalControlError("invalid terminal-control request frame")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError) as exc:
        raise TerminalControlError("invalid terminal-control JSON") from exc
    if (
        not isinstance(value, dict)
        or set(value) != {"version", "token", "action", "payload"}
        or type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("action") != action
        or not isinstance(value.get("token"), str)
        or not value["token"]
        or not isinstance(value.get("payload"), dict)
    ):
        raise TerminalControlError("invalid terminal-control envelope")
    return value


def encode_frame(frame: dict[str, Any]) -> bytes:
    """Serialize one JSON-line terminal-control frame."""
    return json.dumps(
        frame, separators=(",", ":"), ensure_ascii=False, allow_nan=False,
    ).encode("utf-8") + b"\n"


def encode_result(result: dict[str, Any]) -> bytes:
    """Serialize one JSON-line terminal-control point response."""
    return encode_frame({"version": 1, "result": result})


def _require_nonneg_int(value: Any, name: str) -> int:
    if type(value) is not int or value < 0:
        raise TerminalControlError(f"invalid {name}: expected non-negative integer")
    return value


def _validate_single_line_str(value: Any, name: str, *, max_len: int = MAX_TITLE_LEN) -> str:
    if not isinstance(value, str):
        raise TerminalControlError(f"invalid {name}: expected string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise TerminalControlError(f"invalid {name}: control characters are not allowed")
    stripped = value.strip()
    if not stripped or len(stripped) > max_len:
        raise TerminalControlError(f"invalid {name}: must be 1..{max_len} characters")
    return stripped


def _validate_argv(value: Any) -> list[str]:
    if not isinstance(value, list) or not value or len(value) > MAX_ARGV_LEN:
        raise TerminalControlError(f"invalid argv: expected 1..{MAX_ARGV_LEN} string arguments")
    out: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or "\x00" in item:
            raise TerminalControlError("invalid argv: every element must be a string without NUL")
        if index == 0 and not item:
            raise TerminalControlError("invalid argv: executable at index 0 must be non-empty")
        out.append(item)
    return out


def _validate_timeout_s(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TerminalControlError("invalid timeout_s: expected positive number")
    out = float(value)
    if not math.isfinite(out) or out < 0.2 or out > 60.0:
        raise TerminalControlError("invalid timeout_s: must be finite between 0.2 and 60.0")
    return out


class _InflightOpen:
    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: dict[str, Any] | None = None
        self.ok = False


class TerminalControlRuntime:
    """Resident ``terminal-control-v1`` dispatcher owned by ``WorktreesRuntime``."""

    def __init__(
        self,
        backend: TerminalBackend | None = None,
        *,
        admitted: Callable[[], bool] | None = None,
        state_path: Path | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._backend: TerminalBackend = backend if backend is not None else WezTermCliBackend()
        self._admitted = admitted
        self._closed: str | None = "unready"
        self._state_store = TerminalControlStateStore(
            state_path,
            receipt_ttl_s=_OPEN_RECEIPT_TTL_S,
            max_receipts=_MAX_OPEN_RECEIPTS,
        )
        self._pane_worktrees: dict[tuple[str, int], str] = {}
        self._open_receipts: dict[str, dict[str, Any]] = {}
        self._open_inflight: dict[str, _InflightOpen] = {}

    def set_backend(self, backend: TerminalBackend) -> None:
        with self._lock:
            self._backend = backend

    def activate(self) -> None:
        with self._lock:
            self._closed = None

    def close(self, reason: str = "draining") -> None:
        with self._lock:
            self._closed = reason

    def counts(self, server: ControlServer) -> dict[str, int]:
        return {ACTION: server.current_read_count(ACTION)}

    def _check_admitted(self) -> tuple[TerminalBackend, dict[str, Any] | None]:
        with self._lock:
            closed = self._closed
            backend = self._backend
            admitted = self._admitted
        if closed is not None:
            return backend, error_envelope("unavailable", f"terminal control is {closed}")
        if admitted is not None and not admitted():
            return backend, error_envelope("unavailable", "terminal control owner is superseded")
        return backend, None

    def _get_pane_associations(self, incarnation: str) -> dict[int, str]:
        if self._state_store.path is not None:
            return self._state_store.list_pane_associations(incarnation)
        with self._lock:
            return {
                pid: wt for (inc, pid), wt in self._pane_worktrees.items()
                if inc == incarnation
            }

    def _set_pane_association(self, incarnation: str, pane_id: int, worktree_id: str) -> None:
        if self._state_store.path is not None:
            self._state_store.set_pane_association(incarnation, pane_id, worktree_id)
            return
        with self._lock:
            self._pane_worktrees[(incarnation, pane_id)] = worktree_id

    def _remove_pane_association(self, incarnation: str, pane_id: int) -> None:
        if self._state_store.path is not None:
            self._state_store.remove_pane_association(incarnation, pane_id)
            return
        with self._lock:
            self._pane_worktrees.pop((incarnation, pane_id), None)

    def _get_receipt(self, operation_key: str, *, incarnation: str) -> dict[str, Any] | None:
        if self._state_store.path is not None:
            return self._state_store.get_receipt(operation_key, incarnation=incarnation)
        with self._lock:
            now = time.time()
            self._prune_receipts_locked(now)
            entry = self._open_receipts.get(operation_key)
            if entry is None or entry.get("incarnation") != incarnation:
                return None
            return dict(entry)

    def _put_receipt(
        self,
        operation_key: str,
        *,
        incarnation: str,
        status: str,
        payload: Mapping[str, Any],
    ) -> None:
        if self._state_store.path is not None:
            self._state_store.put_receipt(
                operation_key,
                incarnation=incarnation,
                status=status,
                payload=payload,
            )
            return
        with self._lock:
            now = time.time()
            self._prune_receipts_locked(now)
            self._open_receipts[operation_key] = {
                "ts": now,
                "status": status,
                "incarnation": incarnation,
                **dict(payload),
            }

    def _list_panes_with_associations(self, backend: TerminalBackend) -> list[TerminalPane]:
        incarnation = backend.incarnation()
        # Snapshot known associations BEFORE calling backend.list_panes() so a
        # pane added concurrently by _handle_open() is never pruned as stale.
        before_snapshot = self._get_pane_associations(incarnation)
        panes = backend.list_panes()
        live_ids = {p.pane_id for p in panes}
        stale = {pid: wt for pid, wt in before_snapshot.items() if pid not in live_ids}
        if stale:
            if self._state_store.path is not None:
                self._state_store.prune_pane_associations(incarnation, stale)
            else:
                with self._lock:
                    for pid, wt in stale.items():
                        if self._pane_worktrees.get((incarnation, pid)) == wt:
                            self._pane_worktrees.pop((incarnation, pid), None)
        associations = self._get_pane_associations(incarnation)
        enriched: list[TerminalPane] = []
        for pane in panes:
            # Never override fresh backend-inferred worktree_id metadata; only fill
            # missing IDs from the matching backend incarnation.
            explicit_wt = associations.get(pane.pane_id)
            if pane.worktree_id is None and explicit_wt is not None:
                enriched.append(replace(pane, worktree_id=explicit_wt))
            else:
                enriched.append(pane)
        return enriched

    def _prune_receipts_locked(self, now_wall: float) -> None:
        expired = [
            key for key, entry in self._open_receipts.items()
            if now_wall - float(entry.get("ts") or 0.0) > _OPEN_RECEIPT_TTL_S
        ]
        for key in expired:
            self._open_receipts.pop(key, None)
        while len(self._open_receipts) > _MAX_OPEN_RECEIPTS:
            oldest = next(iter(self._open_receipts))
            self._open_receipts.pop(oldest, None)

    def _reconcile_unknown_open(
        self,
        backend: TerminalBackend,
        *,
        incarnation: str,
        operation_key: str,
        entry: Mapping[str, Any],
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        """Reconcile an unknown post-timeout open strictly by operation-specific correlation."""
        raw_before = entry.get("before_pane_ids")
        if not isinstance(raw_before, list):
            return error_envelope(
                "outcome-unknown",
                f"prior open for operation_key {operation_key!r} had no baseline pane snapshot; inspect terminal.list before retrying with a new key",
            )
        before_ids = {int(x) for x in raw_before if isinstance(x, int)}
        expected_wt = entry.get("worktree_id")
        try:
            live_panes = backend.list_panes(timeout_s=timeout_s)
        except TerminalControlError:
            return error_envelope(
                "outcome-unknown",
                f"prior open for operation_key {operation_key!r} timed out and terminal state could not be reconciled",
            )
        new_panes = [p for p in live_panes if p.pane_id not in before_ids]
        # Require operation-key-specific correlation (never match on generic title/worktree_id alone).
        matched = [
            pane for pane in new_panes
            if operation_key in pane.tab_title or operation_key in pane.title
        ]
        if len(matched) == 1:
            adopted = matched[0]
            resolved: dict[str, Any] = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                "pane_id": adopted.pane_id,
                "tab_id": adopted.tab_id,
                "window_id": adopted.window_id,
                "title_applied": True,
                "operation_key": operation_key,
                "replayed": True,
                "reconciled": True,
                **({"worktree_id": expected_wt} if isinstance(expected_wt, str) else {}),
            }
            if isinstance(expected_wt, str) and expected_wt:
                self._set_pane_association(incarnation, adopted.pane_id, expected_wt)
            self._put_receipt(
                operation_key,
                incarnation=incarnation,
                status="resolved",
                payload={"result": resolved},
            )
            return resolved
        return error_envelope(
            "outcome-unknown",
            f"prior open for operation_key {operation_key!r} timed out without unique operation-key correlation; inspect terminal.list before retrying with a new key",
        )

    def _resolve_target_pane_id(
        self,
        backend: TerminalBackend,
        *,
        pane_id: Any,
        worktree_id: Any,
    ) -> tuple[int, str | None]:
        has_pane = pane_id is not None
        has_wt = worktree_id is not None
        if has_pane == has_wt:
            raise TerminalControlError("specify exactly one of pane_id or worktree_id")
        if has_pane:
            return _require_nonneg_int(pane_id, "pane_id"), None
        wt = _validate_single_line_str(worktree_id, "worktree_id", max_len=128)
        matches = [pane for pane in self._list_panes_with_associations(backend) if pane.worktree_id == wt]
        if not matches:
            raise TerminalControlError(
                f"no terminal pane found for worktree_id {wt!r}",
                code="not-found",
            )
        if len(matches) > 1:
            ids = ", ".join(str(p.pane_id) for p in matches)
            raise TerminalControlError(
                f"multiple terminal panes ({ids}) match worktree_id {wt!r}; pass pane_id explicitly",
                code="ambiguous-target",
            )
        return matches[0].pane_id, wt

    def _handle_open(self, backend: TerminalBackend, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - _OPEN_FIELDS:
            raise TerminalControlError("unexpected fields for open")
        argv = _validate_argv(payload["argv"]) if payload.get("argv") is not None else None
        cwd = (
            _validate_single_line_str(payload["cwd"], "cwd", max_len=1024)
            if payload.get("cwd") is not None else None
        )
        window_id = (
            _require_nonneg_int(payload["window_id"], "window_id")
            if payload.get("window_id") is not None else None
        )
        raw_new_window = payload.get("new_window", False)
        if type(raw_new_window) is not bool:
            raise TerminalControlError("invalid new_window: expected boolean")
        if raw_new_window and window_id is not None:
            raise TerminalControlError("pass either new_window or window_id, not both")
        workspace = (
            _validate_single_line_str(payload["workspace"], "workspace", max_len=128)
            if payload.get("workspace") is not None else None
        )
        if workspace is not None and not raw_new_window:
            raise TerminalControlError("workspace requires new_window=true")
        tab_title = (
            _validate_single_line_str(payload["tab_title"], "tab_title")
            if payload.get("tab_title") is not None else None
        )
        worktree_id = (
            _validate_single_line_str(payload["worktree_id"], "worktree_id", max_len=128)
            if payload.get("worktree_id") is not None else None
        )
        operation_key = (
            _validate_single_line_str(payload["operation_key"], "operation_key", max_len=128)
            if payload.get("operation_key") is not None else None
        )
        timeout_s = (
            _validate_timeout_s(payload["timeout_s"])
            if payload.get("timeout_s") is not None else None
        )
        if tab_title is None and worktree_id is not None:
            tab_title = worktree_id

        incarnation = backend.incarnation()
        total_budget = timeout_s if timeout_s is not None else DEFAULT_COMMAND_TIMEOUT_S
        deadline = time.monotonic() + total_budget

        inflight: _InflightOpen | None = None
        if operation_key is not None:
            wait_target: _InflightOpen | None = None
            with self._lock:
                existing = self._open_inflight.get(operation_key)
                if existing is not None:
                    wait_target = existing
                else:
                    inflight = _InflightOpen()
                    self._open_inflight[operation_key] = inflight
            if wait_target is not None:
                wait_rem = max(0.05, deadline - time.monotonic())
                if not wait_target.done.wait(timeout=wait_rem):
                    raise TerminalControlError(
                        "concurrent open with matching operation_key timed out",
                        code="timeout",
                    )
                if wait_target.ok and wait_target.result is not None:
                    return {**wait_target.result, "replayed": True}
                if wait_target.result is not None:
                    return dict(wait_target.result)
                raise TerminalControlError("concurrent open failed", code="command-failed")

        before_pane_ids: list[int] | None = None
        try:
            if operation_key is not None:
                # Check persistent store under single-owner in-flight slot before spawning.
                rechecked = self._get_receipt(operation_key, incarnation=incarnation)
                if rechecked is not None:
                    if rechecked.get("status") == "resolved" and isinstance(rechecked.get("result"), dict):
                        replayed = {**rechecked["result"], "replayed": True}
                        if inflight is not None:
                            inflight.result = replayed
                            inflight.ok = True
                        return replayed
                    rem = max(0.1, deadline - time.monotonic())
                    rec_res = self._reconcile_unknown_open(
                        backend,
                        incarnation=incarnation,
                        operation_key=operation_key,
                        entry=rechecked,
                        timeout_s=rem,
                    )
                    if inflight is not None:
                        inflight.result = rec_res
                        inflight.ok = bool(rec_res.get("ok"))
                    return rec_res

                disc_rem = deadline - time.monotonic()
                if disc_rem < 0.15:
                    raise TerminalControlError(
                        "open operation budget exhausted before baseline discovery",
                        code="timeout",
                    )
                try:
                    before_pane_ids = [
                        p.pane_id for p in backend.list_panes(timeout_s=min(disc_rem * 0.4, disc_rem - 0.1))
                    ]
                except TerminalControlError:
                    before_pane_ids = None

                # Persist an in-progress unknown receipt BEFORE invoking spawn so a
                # crash/replacement mid-spawn never forgets the key.
                self._put_receipt(
                    operation_key,
                    incarnation=incarnation,
                    status="unknown",
                    payload={
                        "before_pane_ids": before_pane_ids,
                        "worktree_id": worktree_id,
                        "tab_title": tab_title,
                    },
                )

            _, gate_err = self._check_admitted()
            if gate_err is not None:
                if inflight is not None:
                    inflight.result = gate_err
                return gate_err

            spawn_rem = deadline - time.monotonic()
            if spawn_rem < 0.1:
                raise TerminalControlError(
                    "open operation budget exhausted before pane creation",
                    code="timeout",
                )
            opened = backend.open_pane(
                argv=argv,
                cwd=cwd,
                window_id=window_id,
                new_window=raw_new_window,
                workspace=workspace,
                tab_title=tab_title,
                timeout_s=spawn_rem,
            )
            pane_id = _opt_int(opened.get("pane_id"))
            if worktree_id is not None and pane_id is not None:
                self._set_pane_association(incarnation, pane_id, worktree_id)
            result: dict[str, Any] = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                **opened,
                **({"worktree_id": worktree_id} if worktree_id is not None else {}),
                **({"operation_key": operation_key, "replayed": False} if operation_key is not None else {}),
            }
            if inflight is not None and operation_key is not None:
                self._put_receipt(
                    operation_key,
                    incarnation=incarnation,
                    status="resolved",
                    payload={"result": result},
                )
                inflight.result = result
                inflight.ok = True
            return result
        except TerminalControlError as exc:
            err = error_envelope(exc.code, str(exc))
            if inflight is not None:
                inflight.result = err
            return err
        finally:
            if inflight is not None and operation_key is not None:
                with self._lock:
                    if self._open_inflight.get(operation_key) is inflight:
                        self._open_inflight.pop(operation_key, None)
                inflight.done.set()

    def handle(self, payload: dict[str, Any]) -> dict[str, Any]:
        backend, gate_err = self._check_admitted()
        if gate_err is not None:
            return gate_err

        try:
            cv = payload.get("contract_version", CONTRACT_VERSION)
            if type(cv) is not int or cv != CONTRACT_VERSION:
                raise TerminalControlError("unsupported terminal-control contract_version")
            op = payload.get("op")
            if not isinstance(op, str) or op not in SUPPORTED_OPS:
                raise TerminalControlError(f"unsupported terminal-control op: {op!r}")

            if op == "capabilities":
                if set(payload) - _CAPABILITIES_FIELDS:
                    raise TerminalControlError("unexpected fields for capabilities")
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "capability": CAPABILITY,
                    "backend": backend.name,
                    "available": backend.is_available(),
                    "executable": backend.executable_path(),
                    "ops": sorted(SUPPORTED_OPS),
                }

            if op == "list":
                if set(payload) - _LIST_FIELDS:
                    raise TerminalControlError("unexpected fields for list")
                wt_filter = (
                    _validate_single_line_str(payload["worktree_id"], "worktree_id", max_len=128)
                    if payload.get("worktree_id") is not None else None
                )
                ws_filter = (
                    _validate_single_line_str(payload["workspace"], "workspace", max_len=128)
                    if payload.get("workspace") is not None else None
                )
                win_filter = (
                    _require_nonneg_int(payload["window_id"], "window_id")
                    if payload.get("window_id") is not None else None
                )
                panes = self._list_panes_with_associations(backend)
                if wt_filter is not None:
                    panes = [p for p in panes if p.worktree_id == wt_filter]
                if ws_filter is not None:
                    panes = [p for p in panes if p.workspace == ws_filter]
                if win_filter is not None:
                    panes = [p for p in panes if p.window_id == win_filter]
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "panes": [p.to_dict() for p in panes],
                }

            if op == "open":
                return self._handle_open(backend, payload)

            if op == "focus":
                if set(payload) - _TARGET_FIELDS:
                    raise TerminalControlError("unexpected fields for focus")
                pane_id, resolved_wt = self._resolve_target_pane_id(
                    backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
                )
                _, recheck_err = self._check_admitted()
                if recheck_err is not None:
                    return recheck_err
                backend.focus_pane(pane_id)
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "pane_id": pane_id,
                    "worktree_id": resolved_wt,
                }

            if op == "close":
                if set(payload) - _TARGET_FIELDS:
                    raise TerminalControlError("unexpected fields for close")
                pane_id, resolved_wt = self._resolve_target_pane_id(
                    backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
                )
                _, recheck_err = self._check_admitted()
                if recheck_err is not None:
                    return recheck_err
                backend.close_pane(pane_id)
                self._remove_pane_association(backend.incarnation(), pane_id)
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "pane_id": pane_id,
                    "worktree_id": resolved_wt,
                }

            if set(payload) - _SET_TITLE_FIELDS:
                raise TerminalControlError("unexpected fields for set_title")
            title = _validate_single_line_str(payload.get("title"), "title")
            pane_id, resolved_wt = self._resolve_target_pane_id(
                backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
            )
            _, recheck_err = self._check_admitted()
            if recheck_err is not None:
                return recheck_err
            backend.set_tab_title(pane_id, title)
            return {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                "pane_id": pane_id,
                "worktree_id": resolved_wt,
                "title": title,
            }
        except TerminalControlError as exc:
            return error_envelope(exc.code, str(exc))


def _loopback_rpc(
    host: str,
    port: int,
    token: str,
    action: str,
    payload: dict[str, Any],
    *,
    deadline: float,
) -> dict[str, Any]:
    request_bytes = encode_frame({
        "version": 1,
        "token": token,
        "action": action,
        "payload": payload,
    })
    remaining = max(0.1, deadline - time.monotonic())
    with socket.create_connection((host, port), timeout=min(remaining, 1.0)) as sock:
        sock.settimeout(max(0.1, deadline - time.monotonic()))
        sock.sendall(request_bytes)
        chunks: list[bytes] = []
        total = 0
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("status-monitor response timed out")
            sock.settimeout(rem)
            chunk = sock.recv(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > FRAME_BYTES:
                raise ValueError("status-monitor response exceeded frame bound")
            chunks.append(chunk)
            if b"\n" in chunk:
                break
    raw = b"".join(chunks).partition(b"\n")[0]
    if not raw.strip():
        raise ValueError("empty response from status-monitor")
    decoded = json.loads(raw.decode("utf-8"))
    result = decoded.get("result") if isinstance(decoded, dict) else None
    if not isinstance(result, dict):
        raise ValueError("status-monitor response missing result object")
    return result


def call_terminal_control(
    payload: dict[str, Any],
    *,
    runtime_home: Path | None = None,
    timeout: float = DEFAULT_COMMAND_TIMEOUT_S,
) -> dict[str, Any]:
    """Send one ``terminal-control`` request to the local resident ``status-monitor``."""
    from zdd import routing

    from . import status_monitor_cutover, status_monitor_runtime

    root = runtime_home if runtime_home is not None else status_monitor_runtime._aw_runtime_home()
    endpoint = routing.read_active_endpoint(root / "status-monitor-routing")
    if endpoint is None:
        return error_envelope("monitor-unavailable", "resident status-monitor is not running")
    if endpoint.client_host not in {"127.0.0.1", "::1"}:
        return error_envelope("monitor-unavailable", "resident route is not loopback")
    token = status_monitor_cutover.read_control_token(root)
    if not token:
        return error_envelope("monitor-unavailable", "resident status-monitor token is unavailable")

    effective_timeout = max(0.5, float(timeout))
    deadline = time.monotonic() + effective_timeout
    try:
        health = _loopback_rpc(
            endpoint.client_host,
            endpoint.port,
            token,
            "health",
            {},
            deadline=min(deadline, time.monotonic() + 1.5),
        )
    except TimeoutError:
        return error_envelope("timeout", "status-monitor health check timed out")
    except (OSError, ValueError) as exc:
        return error_envelope("monitor-unavailable", f"status-monitor health check failed: {exc}")

    caps = health.get("capabilities")
    if not isinstance(caps, list) or CAPABILITY not in caps:
        return error_envelope(
            "capability-unavailable",
            "resident status-monitor does not support terminal-control-v1; restart or update status-monitor (or pass --direct for local backend access)",
        )

    wire_payload: dict[str, Any] = {"contract_version": CONTRACT_VERSION, **payload}
    if wire_payload.get("op") == "open" and "timeout_s" not in wire_payload:
        remaining = max(0.2, deadline - time.monotonic())
        budget = min(60.0, max(0.2, min(remaining * 0.85, remaining - 0.2)))
        wire_payload["timeout_s"] = round(budget, 3)

    try:
        return _loopback_rpc(
            endpoint.client_host,
            endpoint.port,
            token,
            ACTION,
            wire_payload,
            deadline=deadline,
        )
    except TimeoutError:
        return error_envelope("timeout", "status-monitor terminal-control request timed out")
    except ValueError as exc:
        return error_envelope("invalid-response", f"invalid status-monitor response: {exc}")
    except OSError as exc:
        return error_envelope("monitor-unavailable", f"status-monitor connection failed: {exc}")
