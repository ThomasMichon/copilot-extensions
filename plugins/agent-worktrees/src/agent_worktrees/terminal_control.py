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
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .json_contract import unique_object
from .terminal_control_attachments import (
    TerminalAttachment as TerminalAttachment, TerminalAttachmentStore as TerminalAttachmentStore,
    capture_terminal_anchor as capture_terminal_anchor, dispatch_attach_op as dispatch_attach_op,
    enrich_panes_with_attachments as enrich_panes_with_attachments,
    list_panes_snapshot as list_panes_snapshot,
)
from .terminal_control_drivers import (
    DRIVER_NAMES as DRIVER_NAMES, ENV_TERMINAL_DRIVER as ENV_TERMINAL_DRIVER,
    KonsoleBackend as KonsoleBackend, NullTerminalBackend as NullTerminalBackend,
    TabbyBackend as TabbyBackend, WindowsTerminalBackend as WindowsTerminalBackend,
    backend_supported_ops as backend_supported_ops,
    discover_available_drivers as discover_available_drivers,
    resolve_terminal_backend as resolve_terminal_backend,
)
from .terminal_control_state import ReceiptStoreUnavailable, TerminalControlStateStore
from .terminal_control_wezterm import (
    DEFAULT_COMMAND_TIMEOUT_S as DEFAULT_COMMAND_TIMEOUT_S, ENV_WEZTERM_BIN as ENV_WEZTERM_BIN,
    SubprocessRunner as SubprocessRunner, TerminalBackend as TerminalBackend,
    TerminalControlError as TerminalControlError, TerminalPane as TerminalPane,
    WezTermCliBackend as WezTermCliBackend, discover_wezterm_binary as discover_wezterm_binary,
    infer_machine_tag as infer_machine_tag, infer_worktree_id as infer_worktree_id,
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
ATTACHMENT_OPS = frozenset({"attach_register", "attach_release", "attach_list"})

_LIST_FIELDS = frozenset({"contract_version", "op", "worktree_id", "workspace", "window_id"})
_CAPABILITIES_FIELDS = frozenset({"contract_version", "op"})
_OPEN_FIELDS = frozenset({
    "contract_version", "op", "argv", "cwd", "window_id", "new_window",
    "workspace", "tab_title", "worktree_id", "operation_key", "timeout_s",
})
_RECEIPT_TTL_S = 300.0
_MAX_RECEIPTS = 256
_FINALIZE_RESERVE_S = 0.25
_TARGET_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id"})
_CLOSE_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id", "operation_key", "timeout_s"})
_SET_TITLE_FIELDS = frozenset({"contract_version", "op", "pane_id", "worktree_id", "title"})


def error_envelope(code: str, message: str) -> dict[str, Any]:
    """Build a structured ``terminal-control-v1`` error payload."""
    return {"ok": False, "contract_version": CONTRACT_VERSION, "error": {"code": code, "message": message}}


def decode_request(raw: bytes, action: str) -> dict[str, Any]:
    """Strictly validate one authenticated JSON-line ``terminal-control`` request."""
    if action not in ACTIONS or len(raw) > FRAME_BYTES or not raw.endswith(b"\n"):
        raise TerminalControlError("invalid terminal-control request frame")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    except (UnicodeError, ValueError) as exc:
        raise TerminalControlError("invalid terminal-control JSON") from exc
    if (
        not isinstance(value, dict) or set(value) != {"version", "token", "action", "payload"}
        or type(value.get("version")) is not int or value["version"] != 1
        or value.get("action") != action or not isinstance(value.get("token"), str)
        or not value["token"] or not isinstance(value.get("payload"), dict)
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


class _InflightOp:
    def __init__(self, request_fingerprint: dict[str, Any]) -> None:
        self.request_fingerprint = request_fingerprint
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
        self._config_error: str | None = None
        if backend is not None:
            self._backend: TerminalBackend = backend
        else:
            try:
                self._backend = resolve_terminal_backend()
            except TerminalControlError as exc:
                self._backend = NullTerminalBackend()
                self._config_error = str(exc)
        self._admitted = admitted
        self._closed: str | None = "unready"
        self._state_store = TerminalControlStateStore(
            state_path, receipt_ttl_s=_RECEIPT_TTL_S, max_receipts=_MAX_RECEIPTS,
        )
        self._attachments = TerminalAttachmentStore(state_path)
        self._receipts: dict[str, dict[str, Any]] = {}
        self._inflight: dict[str, _InflightOp] = {}

    def set_backend(self, backend: TerminalBackend) -> None:
        with self._lock:
            self._backend = backend
            self._config_error = None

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

    def _prune_memory_receipts_locked(self, now_wall: float) -> None:
        # Only expire/evict resolved open receipts; never drop unresolved rows or close tombstones.
        expired = [
            key for key, entry in self._receipts.items()
            if entry.get("status") == "resolved"
            and not key.startswith("close:")
            and now_wall - float(entry.get("ts") or 0.0) > _RECEIPT_TTL_S
        ]
        for key in expired:
            self._receipts.pop(key, None)
        resolved_open_keys = [
            k for k, v in self._receipts.items()
            if v.get("status") == "resolved" and not k.startswith("close:")
        ]
        while len(resolved_open_keys) > _MAX_RECEIPTS:
            oldest = resolved_open_keys.pop(0)
            self._receipts.pop(oldest, None)

    def _claim_key(
        self,
        scoped_key: str,
        *,
        request_fingerprint: dict[str, Any],
        deadline: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        if self._state_store.path is not None:
            try:
                return self._state_store.claim_key(
                    scoped_key,
                    request_fingerprint=request_fingerprint,
                    deadline=deadline,
                )
            except ReceiptStoreUnavailable as exc:
                code = "timeout" if "deadline" in str(exc) else "unavailable"
                raise TerminalControlError(str(exc), code=code) from exc
        with self._lock:
            now = time.time()
            self._prune_memory_receipts_locked(now)
            existing = self._receipts.get(scoped_key)
            if existing is not None:
                return False, dict(existing)
            self._receipts[scoped_key] = {
                "ts": now,
                "status": "pending",
                "request_fingerprint": dict(request_fingerprint),
            }
            return True, None

    def _release_unattempted_key(self, scoped_key: str, *, deadline: float | None = None) -> None:
        if self._state_store.path is not None:
            self._state_store.release_unattempted(scoped_key, deadline=deadline)
            return
        with self._lock:
            existing = self._receipts.get(scoped_key)
            if existing is not None and existing.get("status") == "pending":
                self._receipts.pop(scoped_key, None)

    def _finalize_key(
        self,
        scoped_key: str,
        *,
        status: str,
        payload: dict[str, Any],
        deadline: float | None = None,
    ) -> str | None:
        if self._state_store.path is not None:
            effective_deadline = (
                max(deadline, time.monotonic() + _FINALIZE_RESERVE_S)
                if deadline is not None else None
            )
            try:
                self._state_store.finalize_key(
                    scoped_key,
                    status=status,
                    payload=payload,
                    deadline=effective_deadline,
                )
            except ReceiptStoreUnavailable as exc:
                return str(exc)
            return None
        with self._lock:
            now = time.time()
            self._receipts[scoped_key] = {"ts": now, "status": status, **payload}
            self._prune_memory_receipts_locked(now)
        return None

    def _list_panes_snapshot(
        self, backend: TerminalBackend, *, timeout_s: float | None = None,
    ) -> tuple[list[TerminalPane], str | None]:
        return list_panes_snapshot(self._attachments, backend, timeout_s=timeout_s)

    def _resolve_target_pane_id(
        self,
        backend: TerminalBackend,
        *,
        pane_id: Any,
        worktree_id: Any,
        deadline: float | None = None,
    ) -> tuple[int, str | None, str | None]:
        has_pane = pane_id is not None
        has_wt = worktree_id is not None
        if has_pane == has_wt:
            raise TerminalControlError("specify exactly one of pane_id or worktree_id")
        if has_pane:
            return _require_nonneg_int(pane_id, "pane_id"), None, backend.incarnation()
        wt = _validate_single_line_str(worktree_id, "worktree_id", max_len=128)
        list_timeout: float | None = None
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem < 0.1:
                raise TerminalControlError(
                    "operation budget exhausted before target pane lookup",
                    code="timeout",
                )
            list_timeout = rem
        panes, lookup_inc = self._list_panes_snapshot(backend, timeout_s=list_timeout)
        if not lookup_inc:
            raise TerminalControlError(
                "terminal mux identity is ambiguous or unobservable; cannot safely mutate by worktree_id without an explicit mux socket",
                code="unavailable",
            )
        matches = [pane for pane in panes if pane.worktree_id == wt]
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
        return matches[0].pane_id, wt, lookup_inc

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
        elif worktree_id is not None and tab_title is not None:
            if infer_worktree_id(tab_title=tab_title) != worktree_id:
                raise TerminalControlError(
                    f"custom tab_title {tab_title!r} does not carry worktree_id {worktree_id!r}; "
                    "include the worktree_id in tab_title (or omit tab_title) so the pane stays addressable across restarts"
                )

        request_fingerprint: dict[str, Any] = {
            "argv": argv,
            "cwd": cwd,
            "window_id": window_id,
            "new_window": raw_new_window,
            "workspace": workspace,
            "tab_title": tab_title,
            "worktree_id": worktree_id,
        }
        total_budget = timeout_s if timeout_s is not None else DEFAULT_COMMAND_TIMEOUT_S
        deadline = time.monotonic() + total_budget

        scoped_key = f"open:{operation_key}" if operation_key is not None else None
        inflight: _InflightOp | None = None
        claimed_key = False
        if scoped_key is not None:
            wait_target: _InflightOp | None = None
            with self._lock:
                existing_inflight = self._inflight.get(scoped_key)
                if existing_inflight is not None:
                    if existing_inflight.request_fingerprint != request_fingerprint:
                        return error_envelope(
                            "invalid-request",
                            f"operation_key {operation_key!r} is already bound to a different open request",
                        )
                    wait_target = existing_inflight
                else:
                    inflight = _InflightOp(request_fingerprint)
                    self._inflight[scoped_key] = inflight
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

        attempted_spawn = False
        try:
            if scoped_key is not None:
                won, existing_rec = self._claim_key(
                    scoped_key,
                    request_fingerprint=request_fingerprint,
                    deadline=deadline,
                )
                if not won:
                    stored_fp = existing_rec.get("request_fingerprint") if existing_rec else None
                    if isinstance(stored_fp, dict) and stored_fp != request_fingerprint:
                        mismatch = error_envelope(
                            "invalid-request",
                            f"operation_key {operation_key!r} is already bound to a different open request",
                        )
                        if inflight is not None:
                            inflight.result = mismatch
                        return mismatch
                    if (
                        existing_rec is not None
                        and existing_rec.get("status") == "resolved"
                        and isinstance(existing_rec.get("result"), dict)
                    ):
                        cached_res = existing_rec["result"]
                        stored_inc = existing_rec.get("incarnation")
                        cached_pid = cached_res.get("pane_id")
                        # Replay launch-only acks directly without contacting the terminal;
                        # retain live-pane + incarnation validation whenever pane_id is tracked.
                        if cached_res.get("launched") is True and cached_pid is None and stored_inc is None:
                            stale = False
                        else:
                            current_inc = backend.incarnation()
                            stale = (
                                not isinstance(stored_inc, str) or not stored_inc
                                or not isinstance(current_inc, str) or not current_inc
                                or stored_inc != current_inc or type(cached_pid) is not int
                            )
                            if not stale:
                                try:
                                    live_panes, list_inc = self._list_panes_snapshot(
                                        backend, timeout_s=max(0.1, deadline - time.monotonic()),
                                    )
                                except TerminalControlError:
                                    stale = True
                                else:
                                    if list_inc != stored_inc or not any(p.pane_id == cached_pid for p in live_panes):
                                        stale = True
                        if stale:
                            stale_err = error_envelope(
                                "stale-receipt",
                                f"prior open receipt for operation_key {operation_key!r} is stale after pane close or mux restart; inspect terminal.list and retry with a new operation_key",
                            )
                            if inflight is not None:
                                inflight.result = stale_err
                            return stale_err
                        replayed = {**cached_res, "replayed": True}
                        if inflight is not None:
                            inflight.result = replayed
                            inflight.ok = True
                        return replayed
                    unk_err = error_envelope(
                        "outcome-unknown",
                        f"operation_key {operation_key!r} is already pending or timed out; inspect terminal.list before retrying with a new key",
                    )
                    if inflight is not None:
                        inflight.result = unk_err
                    return unk_err
                claimed_key = True

            _, gate_err = self._check_admitted()
            if gate_err is not None:
                if claimed_key and scoped_key is not None:
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                    claimed_key = False
                if inflight is not None:
                    inflight.result = gate_err
                return gate_err

            reserve = _FINALIZE_RESERVE_S if claimed_key else 0.0
            spawn_rem = deadline - time.monotonic() - reserve
            if spawn_rem < 0.1:
                if claimed_key and scoped_key is not None:
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                    claimed_key = False
                raise TerminalControlError(
                    "open operation budget exhausted before pane creation",
                    code="timeout",
                )

            attempted_spawn = True
            opened = dict(
                backend.open_pane(
                    argv=argv,
                    cwd=cwd,
                    window_id=window_id,
                    new_window=raw_new_window,
                    workspace=workspace,
                    tab_title=tab_title,
                    timeout_s=spawn_rem,
                )
            )
            created_inc = opened.pop("_incarnation", None)
            result: dict[str, Any] = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                **opened,
                **({"worktree_id": worktree_id} if worktree_id is not None else {}),
                **({"operation_key": operation_key, "replayed": False} if operation_key is not None else {}),
            }
            if claimed_key and scoped_key is not None:
                persist_err = self._finalize_key(
                    scoped_key,
                    status="resolved",
                    payload={
                        "result": result,
                        "request_fingerprint": request_fingerprint,
                        "incarnation": created_inc,
                        "tab_title": tab_title,
                        "worktree_id": worktree_id,
                    },
                    deadline=deadline,
                )
                claimed_key = False
                if persist_err is not None:
                    err_env = error_envelope(
                        "receipt-persistence-failed",
                        f"pane {opened.get('pane_id')} was opened, but persisting open receipt failed: {persist_err}",
                    )
                    err_env["pane_id"] = opened.get("pane_id")
                    err_env["tab_id"] = opened.get("tab_id")
                    err_env["window_id"] = opened.get("window_id")
                    if worktree_id is not None:
                        err_env["worktree_id"] = worktree_id
                    if operation_key is not None:
                        err_env["operation_key"] = operation_key
                    if inflight is not None:
                        inflight.result = err_env
                    return err_env
            if inflight is not None:
                inflight.result = result
                inflight.ok = True
            return result
        except TerminalControlError as exc:
            err = error_envelope(exc.code, str(exc))
            if claimed_key and scoped_key is not None:
                if not attempted_spawn or exc.code in {"backend-unavailable", "unsupported-op", "invalid-request"}:
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                else:
                    self._finalize_key(
                        scoped_key,
                        status="unknown",
                        payload={
                            "error": err["error"],
                            "request_fingerprint": request_fingerprint,
                        },
                        deadline=deadline,
                    )
                claimed_key = False
            if inflight is not None:
                inflight.result = err
            return err
        finally:
            if inflight is not None and scoped_key is not None:
                with self._lock:
                    if self._inflight.get(scoped_key) is inflight:
                        self._inflight.pop(scoped_key, None)
                inflight.done.set()

    def _handle_close(self, backend: TerminalBackend, payload: dict[str, Any]) -> dict[str, Any]:
        if set(payload) - _CLOSE_FIELDS:
            raise TerminalControlError("unexpected fields for close")
        raw_pane_id = payload.get("pane_id")
        raw_worktree_id = payload.get("worktree_id")
        if (raw_pane_id is not None) == (raw_worktree_id is not None):
            raise TerminalControlError("specify exactly one of pane_id or worktree_id")
        req_pane_id = _require_nonneg_int(raw_pane_id, "pane_id") if raw_pane_id is not None else None
        req_wt = (
            _validate_single_line_str(raw_worktree_id, "worktree_id", max_len=128)
            if raw_worktree_id is not None else None
        )
        operation_key = (
            _validate_single_line_str(payload["operation_key"], "operation_key", max_len=128)
            if payload.get("operation_key") is not None else None
        )
        timeout_s = (
            _validate_timeout_s(payload["timeout_s"])
            if payload.get("timeout_s") is not None else None
        )
        request_fingerprint: dict[str, Any] = {"pane_id": req_pane_id, "worktree_id": req_wt}
        scoped_key = f"close:{operation_key}" if operation_key is not None else None
        total_budget = timeout_s if timeout_s is not None else DEFAULT_COMMAND_TIMEOUT_S
        deadline = time.monotonic() + total_budget

        inflight: _InflightOp | None = None
        claimed_key = False
        if scoped_key is not None:
            wait_target: _InflightOp | None = None
            with self._lock:
                existing_inflight = self._inflight.get(scoped_key)
                if existing_inflight is not None:
                    if existing_inflight.request_fingerprint != request_fingerprint:
                        return error_envelope(
                            "invalid-request",
                            f"operation_key {operation_key!r} is already bound to a different close target",
                        )
                    wait_target = existing_inflight
                else:
                    inflight = _InflightOp(request_fingerprint)
                    self._inflight[scoped_key] = inflight
            if wait_target is not None:
                if not wait_target.done.wait(timeout=max(0.05, deadline - time.monotonic())):
                    raise TerminalControlError(
                        "concurrent close with matching operation_key timed out",
                        code="timeout",
                    )
                if wait_target.ok and wait_target.result is not None:
                    return {**wait_target.result, "replayed": True}
                if wait_target.result is not None:
                    return dict(wait_target.result)
                raise TerminalControlError("concurrent close failed", code="command-failed")

        attempted_close = False
        resolved_pane_id: int | None = None
        resolved_wt: str | None = None
        try:
            if scoped_key is not None:
                won, existing_rec = self._claim_key(
                    scoped_key,
                    request_fingerprint=request_fingerprint,
                    deadline=deadline,
                )
                if not won:
                    stored_fp = existing_rec.get("request_fingerprint") if existing_rec else None
                    if isinstance(stored_fp, dict) and stored_fp != request_fingerprint:
                        mismatch = error_envelope(
                            "invalid-request",
                            f"operation_key {operation_key!r} is already bound to a different close target",
                        )
                        if inflight is not None:
                            inflight.result = mismatch
                        return mismatch
                    if (
                        existing_rec is not None
                        and existing_rec.get("status") == "resolved"
                        and isinstance(existing_rec.get("result"), dict)
                    ):
                        replayed = {**existing_rec["result"], "replayed": True}
                        if inflight is not None:
                            inflight.result = replayed
                            inflight.ok = True
                        return replayed
                    prior_pid = existing_rec.get("pane_id") if existing_rec else None
                    pid_note = f" (resolved pane_id={prior_pid})" if type(prior_pid) is int else ""
                    unk_err = error_envelope(
                        "outcome-unknown",
                        f"close operation_key {operation_key!r}{pid_note} is pending or its outcome is unknown; inspect terminal.list before retrying with a new key",
                    )
                    if inflight is not None:
                        inflight.result = unk_err
                    return unk_err
                claimed_key = True

            resolved_pane_id, resolved_wt, lookup_inc = self._resolve_target_pane_id(
                backend, pane_id=req_pane_id, worktree_id=req_wt, deadline=deadline,
            )
            _, recheck_err = self._check_admitted()
            if recheck_err is not None:
                if claimed_key and scoped_key is not None:
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                    claimed_key = False
                if inflight is not None:
                    inflight.result = recheck_err
                return recheck_err

            reserve = _FINALIZE_RESERVE_S if claimed_key else 0.0
            close_rem = deadline - time.monotonic() - reserve
            if close_rem < 0.1:
                if claimed_key and scoped_key is not None:
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                    claimed_key = False
                raise TerminalControlError(
                    "close operation budget exhausted before closing pane",
                    code="timeout",
                )

            attempted_close = True
            backend.close_pane(resolved_pane_id, timeout_s=close_rem, expected_incarnation=lookup_inc)
            result: dict[str, Any] = {
                "ok": True,
                "contract_version": CONTRACT_VERSION,
                "backend": backend.name,
                "pane_id": resolved_pane_id,
                "worktree_id": resolved_wt,
                **({"operation_key": operation_key, "replayed": False} if operation_key is not None else {}),
            }
            if claimed_key and scoped_key is not None:
                persist_err = self._finalize_key(
                    scoped_key,
                    status="resolved",
                    payload={
                        "result": result,
                        "request_fingerprint": request_fingerprint,
                        "pane_id": resolved_pane_id,
                        "worktree_id": resolved_wt,
                        "incarnation": backend.incarnation(),
                    },
                    deadline=deadline,
                )
                claimed_key = False
                if persist_err is not None:
                    err_env = error_envelope(
                        "receipt-persistence-failed",
                        f"pane {resolved_pane_id} was closed, but persisting close receipt failed: {persist_err}",
                    )
                    err_env["pane_id"] = resolved_pane_id
                    if resolved_wt is not None:
                        err_env["worktree_id"] = resolved_wt
                    if operation_key is not None:
                        err_env["operation_key"] = operation_key
                    if inflight is not None:
                        inflight.result = err_env
                    return err_env
            if inflight is not None:
                inflight.result = result
                inflight.ok = True
            return result
        except TerminalControlError as exc:
            err = error_envelope(exc.code, str(exc))
            if claimed_key and scoped_key is not None:
                if not attempted_close or exc.code == "backend-unavailable":
                    self._release_unattempted_key(scoped_key, deadline=deadline)
                else:
                    self._finalize_key(
                        scoped_key,
                        status="unknown",
                        payload={
                            "error": err["error"],
                            "request_fingerprint": request_fingerprint,
                            "pane_id": resolved_pane_id,
                            "worktree_id": resolved_wt,
                            "incarnation": backend.incarnation(),
                        },
                        deadline=deadline,
                    )
                claimed_key = False
            if inflight is not None:
                inflight.result = err
            return err
        finally:
            if inflight is not None and scoped_key is not None:
                with self._lock:
                    if self._inflight.get(scoped_key) is inflight:
                        self._inflight.pop(scoped_key, None)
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
            if isinstance(op, str) and op in ATTACHMENT_OPS:
                return dispatch_attach_op(self._attachments, backend, payload, contract_version=CONTRACT_VERSION)
            if not isinstance(op, str) or op not in SUPPORTED_OPS:
                raise TerminalControlError(f"unsupported terminal-control op: {op!r}")

            backend_ops = backend_supported_ops(backend)
            if op == "capabilities":
                if set(payload) - _CAPABILITIES_FIELDS:
                    raise TerminalControlError("unexpected fields for capabilities")
                cap_res: dict[str, Any] = {
                    "ok": True, "contract_version": CONTRACT_VERSION, "capability": CAPABILITY,
                    "backend": backend.name, "available": backend.is_available(),
                    "executable": backend.executable_path(), "ops": sorted(backend_ops),
                    "available_drivers": discover_available_drivers(),
                    "attachments_supported": True,
                }
                if self._config_error is not None:
                    cap_res["config_error"] = self._config_error
                return cap_res

            if self._config_error is not None:
                raise TerminalControlError(self._config_error, code="invalid-request")
            if op not in backend_ops:
                raise TerminalControlError(
                    f"terminal backend {backend.name!r} does not support {op!r}",
                    code="unsupported-op",
                )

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
                panes, serving_inc = self._list_panes_snapshot(backend)
                fset = backend.focused_pane_ids(expected_incarnation=serving_inc, timeout_s=1.0) if serving_inc and len(panes) > 1 and isinstance(backend, WezTermCliBackend) else None
                if wt_filter is not None:
                    panes = [p for p in panes if p.worktree_id == wt_filter]
                if ws_filter is not None:
                    panes = [p for p in panes if p.workspace == ws_filter]
                if win_filter is not None:
                    panes = [p for p in panes if p.window_id == win_filter]
                list_res: dict[str, Any] = {
                    "ok": True, "contract_version": CONTRACT_VERSION, "backend": backend.name,
                    "panes": [{**p.to_dict(), "is_focused": p.pane_id in fset} if fset else p.to_dict() for p in panes],
                }
                if fset and len(matched := [p.pane_id for p in panes if p.pane_id in fset]) == 1:
                    list_res["focused_pane_id"] = matched[0]
                return list_res

            if op == "open":
                return self._handle_open(backend, payload)

            if op == "focus":
                if set(payload) - _TARGET_FIELDS:
                    raise TerminalControlError("unexpected fields for focus")
                pane_id, resolved_wt, lookup_inc = self._resolve_target_pane_id(
                    backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
                )
                _, recheck_err = self._check_admitted()
                if recheck_err is not None:
                    return recheck_err
                backend.focus_pane(pane_id, expected_incarnation=lookup_inc)
                return {
                    "ok": True,
                    "contract_version": CONTRACT_VERSION,
                    "backend": backend.name,
                    "pane_id": pane_id,
                    "worktree_id": resolved_wt,
                }

            if op == "close":
                return self._handle_close(backend, payload)

            if set(payload) - _SET_TITLE_FIELDS:
                raise TerminalControlError("unexpected fields for set_title")
            title = _validate_single_line_str(payload.get("title"), "title")
            pane_id, resolved_wt, lookup_inc = self._resolve_target_pane_id(
                backend, pane_id=payload.get("pane_id"), worktree_id=payload.get("worktree_id"),
            )
            _, recheck_err = self._check_admitted()
            if recheck_err is not None:
                return recheck_err
            backend.set_tab_title(pane_id, title, expected_incarnation=lookup_inc)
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
    host: str, port: int, token: str, action: str, payload: dict[str, Any], *, deadline: float,
) -> dict[str, Any]:
    request_bytes = encode_frame({"version": 1, "token": token, "action": action, "payload": payload})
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
    payload: dict[str, Any], *, runtime_home: Path | None = None, timeout: float = DEFAULT_COMMAND_TIMEOUT_S,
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
            endpoint.client_host, endpoint.port, token, "health", {},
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
    if wire_payload.get("op") in {"open", "close"} and "timeout_s" not in wire_payload:
        remaining = max(0.2, deadline - time.monotonic())
        budget = min(60.0, max(0.2, min(remaining * 0.85, remaining - 0.2)))
        wire_payload["timeout_s"] = round(budget, 3)

    try:
        return _loopback_rpc(endpoint.client_host, endpoint.port, token, ACTION, wire_payload, deadline=deadline)
    except TimeoutError:
        return error_envelope("timeout", "status-monitor terminal-control request timed out")
    except ValueError as exc:
        return error_envelope("invalid-response", f"invalid status-monitor response: {exc}")
    except OSError as exc:
        return error_envelope("monitor-unavailable", f"status-monitor connection failed: {exc}")
