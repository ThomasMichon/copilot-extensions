"""Cross-generation persistence for terminal-control pane associations and receipts."""

from __future__ import annotations

import json
import os
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

STATE_VERSION = 1
DEFAULT_RECEIPT_TTL_S = 300.0
MAX_OPEN_RECEIPTS = 256


class TerminalControlStateStore:
    """Atomic JSON persistence for explicit pane->worktree mappings and open receipts."""

    def __init__(
        self,
        path: Path | None,
        *,
        receipt_ttl_s: float = DEFAULT_RECEIPT_TTL_S,
        max_receipts: int = MAX_OPEN_RECEIPTS,
    ) -> None:
        self.path = path
        self.receipt_ttl_s = max(1.0, float(receipt_ttl_s))
        self.max_receipts = max(1, int(max_receipts))

    def load(
        self,
        *,
        now_wall: float | None = None,
    ) -> tuple[dict[int, str], dict[str, dict[str, Any]]]:
        """Load persisted pane associations and non-expired open receipts."""
        if self.path is None or not self.path.is_file():
            return {}, {}
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}, {}
        if not isinstance(raw, dict) or raw.get("version") != STATE_VERSION:
            return {}, {}

        panes: dict[int, str] = {}
        raw_panes = raw.get("pane_worktrees")
        if isinstance(raw_panes, Mapping):
            for k, v in raw_panes.items():
                if isinstance(k, str) and k.isdigit() and isinstance(v, str) and v.strip():
                    panes[int(k)] = v.strip()

        now = time.time() if now_wall is None else now_wall
        receipts: dict[str, dict[str, Any]] = {}
        raw_receipts = raw.get("open_receipts")
        if isinstance(raw_receipts, Mapping):
            for key, entry in raw_receipts.items():
                if not isinstance(key, str) or not key or not isinstance(entry, Mapping):
                    continue
                ts = entry.get("ts")
                status = entry.get("status")
                if not isinstance(ts, (int, float)) or isinstance(ts, bool):
                    continue
                if now - float(ts) > self.receipt_ttl_s:
                    continue
                if status not in {"resolved", "unknown"}:
                    continue
                receipts[key] = dict(entry)
        return panes, receipts

    def save(
        self,
        pane_worktrees: Mapping[int, str],
        open_receipts: Mapping[str, Mapping[str, Any]],
        *,
        now_wall: float | None = None,
    ) -> None:
        """Atomically persist pane associations and non-expired receipts."""
        if self.path is None:
            return
        now = time.time() if now_wall is None else now_wall
        pruned_receipts: dict[str, dict[str, Any]] = {}
        for key, entry in open_receipts.items():
            ts = entry.get("ts")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and now - float(ts) <= self.receipt_ttl_s:
                pruned_receipts[key] = dict(entry)
        while len(pruned_receipts) > self.max_receipts:
            oldest = next(iter(pruned_receipts))
            pruned_receipts.pop(oldest, None)

        payload = {
            "version": STATE_VERSION,
            "pane_worktrees": {str(pid): wt for pid, wt in pane_worktrees.items()},
            "open_receipts": pruned_receipts,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".terminal-control-state-",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, separators=(",", ":"), ensure_ascii=False)
                os.replace(tmp_name, self.path)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError:
            pass
