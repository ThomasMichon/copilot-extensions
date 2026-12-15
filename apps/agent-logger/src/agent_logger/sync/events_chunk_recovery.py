"""Native checkpoint recovery parity, window-ordinal markers, and CAR witness helpers.

Copilot CLI derives the active ``v2`` context-window ordinal on resume by
counting durable, non-ephemeral root ``session.context_cleared`` events in the
active ``events.jsonl`` head (without traversing ``session.journal_link``).
If the compact head drops earlier clears below ``recovery/agents/*/checkpoint.json``'s
``writer_window`` or ``binding.source_window``, the runtime fails closed with
``RecoveryError::FutureWindow`` on every ``checkpoint.md`` operation and
``new_context`` rollover.

This module centralizes:
1. Durable root window-event and compaction-event predicates plus minimal
   checkpoint marker reducers so historical prompt/summary payloads do not
   bloat the compact head.
2. Post-clear Context-Aware Recovery (CAR) witness selection so a later
   ``session.compaction_complete`` (or fallback tail) boundary after the latest
   ``session.context_cleared`` does not falsely re-arm ``recovery_hint_due`` or
   ``awaiting_rollover_progress``.
3. Symlink-safe, bounded inspection and fail-closed verification of native
   ``recovery/agents/*/checkpoint.json`` records against a standalone head.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_logger import journal_chain
from agent_logger.sync.events_chunk_backup import is_plain_directory
from agent_logger.sync.events_prune import _event_is_child_owned
from agent_logger.sync.provenance import is_link_or_reparse

MAX_CHECKPOINT_JSON_BYTES = 2 * 1024 * 1024
_MAX_TRACKED_OPEN_TOOLS = 256
_ASSET_ID_RE = re.compile(rb'"assetId"\s*:\s*"([^"]+)"')

# Large payload keys stripped from superseded historical markers in the head's
# `"checkpoint": true` prefix while preserving count/hydration metadata.
_PRIOR_CLEAR_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "initialMessage",
        "summary",
        "summaryContent",
        "messages",
    }
)
_PRIOR_COMPACTION_STRIP_KEYS: frozenset[str] = frozenset(
    {
        "summaryContent",
        "summary",
        "rawSummary",
        "messages",
        "retainedMessages",
        "compactedMessages",
        "requestMessages",
    }
)

# Synthetic user-message sources that do not count as human-directed progress.
_SYNTHETIC_USER_SOURCES: frozenset[str] = frozenset(
    {
        "memory",
        "synthetic",
        "system",
        "recovery",
        "context_recovery",
        "autopilot",
        "schedule",
        "hook",
        "subagent",
    }
)

# Context/artifact bookkeeping tools that do not clear CAR's
# `awaiting_rollover_progress` flag on their own.
BOOKKEEPING_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "session_artifacts",
        "new_context",
        "report_intent",
        "sql",
        "store_memory",
        "update_todo",
        "manage_schedule",
    }
)


class RecoveryParityError(RuntimeError):
    """Raised when native recovery metadata is invalid or incompatible with a head."""


@dataclass(frozen=True)
class RecoveryRecordSummary:
    """Validated summary of one ``recovery/agents/<agent>/checkpoint.json`` file."""

    agent_dir: str
    agent_session_id: str
    is_root: bool
    writer_window: int
    source_window: int | None = None

    @property
    def required_window(self) -> int:
        if self.source_window is not None and self.source_window > self.writer_window:
            return self.source_window
        return self.writer_window


@dataclass(frozen=True)
class RecoveryWindowState:
    """Aggregated native checkpoint window requirements for a session directory.

    Sub-agent records (``agent_session_id != session_id``) maintain their own
    independent window provenance and are recorded separately in
    :attr:`subagent_records`; only root-matching records constrain the root
    ``events.jsonl`` durable ``session.context_cleared`` ordinal.
    """

    root_records: tuple[RecoveryRecordSummary, ...] = ()
    subagent_records: tuple[RecoveryRecordSummary, ...] = ()

    @property
    def required_root_window(self) -> int:
        if not self.root_records:
            return 0
        return max(rec.required_window for rec in self.root_records)


def is_durable_root_context_cleared(ev: dict[str, Any]) -> bool:
    """Return ``True`` when ``ev`` increments the root ``v2`` context-window ordinal."""
    return (
        ev.get("type") == "session.context_cleared"
        and not _event_is_child_owned(ev)
        and ev.get("ephemeral") is not True
    )


def is_durable_root_compaction_complete(ev: dict[str, Any]) -> bool:
    """Return ``True`` when ``ev`` is a durable root ``session.compaction_complete``."""
    return (
        ev.get("type") == "session.compaction_complete"
        and not _event_is_child_owned(ev)
        and ev.get("ephemeral") is not True
    )


def has_non_empty_initial_message(ev: dict[str, Any]) -> bool:
    """Return ``True`` if ``session.context_cleared`` carries a non-empty ``initialMessage``."""
    data = ev.get("data")
    if not isinstance(data, dict):
        return False
    msg = data.get("initialMessage")
    return isinstance(msg, str) and bool(msg.strip())


def event_dedup_key(ev: dict[str, Any]) -> tuple[str, ...]:
    """Return a stable deduplication key for an event across chained segments."""
    ev_id = ev.get("id")
    if isinstance(ev_id, str) and ev_id:
        return ("id", ev_id)
    ts = ev.get("timestamp")
    ev_type = ev.get("type")
    parent = ev.get("parentId")
    return (
        "fallback",
        str(ts) if ts is not None else "",
        str(ev_type) if ev_type is not None else "",
        str(parent) if parent is not None else "",
    )


def reduce_prior_context_cleared(
    ev: dict[str, Any],
    *,
    strip_initial_message: bool = True,
) -> dict[str, Any]:
    """Return a checkpoint-marked copy of a prior durable root ``session.context_cleared``.

    When ``strip_initial_message`` is ``True`` (superseded clears before the
    latest clear), oversized prompt/summary fields are omitted from ``data`` so
    the head stays bounded while remaining eligible for window counting.
    """
    reduced = dict(ev)
    reduced.pop("ephemeral", None)
    raw_data = ev.get("data")
    if isinstance(raw_data, dict):
        if strip_initial_message:
            reduced["data"] = {
                k: v for k, v in raw_data.items() if k not in _PRIOR_CLEAR_STRIP_KEYS
            }
        else:
            reduced["data"] = {k: v for k, v in raw_data.items() if k != "messages"}
    reduced["checkpoint"] = True
    return reduced


def reduce_prior_compaction_complete(ev: dict[str, Any]) -> dict[str, Any]:
    """Return a minimal checkpoint-marked copy of a prior ``session.compaction_complete``.

    Strips heavy summary/message payloads while preserving ``success``,
    ``outcome``, and compact count/token hydration metadata.
    """
    reduced = dict(ev)
    reduced.pop("ephemeral", None)
    raw_data = ev.get("data")
    if isinstance(raw_data, dict):
        reduced["data"] = {
            k: v for k, v in raw_data.items() if k not in _PRIOR_COMPACTION_STRIP_KEYS
        }
    reduced["checkpoint"] = True
    return reduced


def is_qualifying_post_clear_user_message(ev: dict[str, Any]) -> bool:
    """Return ``True`` when ``ev`` clears CAR's ``recovery_hint_due`` after a clear."""
    if (
        ev.get("type") != "user.message"
        or _event_is_child_owned(ev)
        or ev.get("ephemeral") is True
    ):
        return False
    data = ev.get("data")
    if not isinstance(data, dict):
        return True
    if data.get("source") == "memory":
        return False
    if data.get("__copilotContextRecoveryPending") is True:
        return False
    return True


def is_human_directed_user_message(ev: dict[str, Any]) -> bool:
    """Return ``True`` when ``ev`` is a human-directed root ``user.message``."""
    if not is_qualifying_post_clear_user_message(ev):
        return False
    data = ev.get("data")
    if not isinstance(data, dict):
        return True
    if data.get("isAutopilotContinuation") is True:
        return False
    source = data.get("source")
    if isinstance(source, str) and source.lower() in _SYNTHETIC_USER_SOURCES:
        return False
    return True


def non_bookkeeping_tool_call_id(ev: dict[str, Any]) -> str | None:
    """Return ``toolCallId`` if ``ev`` is a root non-bookkeeping ``tool.execution_start``."""
    if (
        ev.get("type") != "tool.execution_start"
        or _event_is_child_owned(ev)
        or ev.get("ephemeral") is True
    ):
        return None
    data = ev.get("data")
    if not isinstance(data, dict):
        return None
    tool_name = data.get("toolName")
    call_id = data.get("toolCallId")
    if not isinstance(tool_name, str) or not tool_name or tool_name in BOOKKEEPING_TOOL_NAMES:
        return None
    if not isinstance(call_id, str) or not call_id:
        return None
    return call_id


def durable_root_tool_complete(ev: dict[str, Any]) -> tuple[str, bool] | None:
    """Return ``(toolCallId, succeeded)`` for a durable root ``tool.execution_complete``."""
    if (
        ev.get("type") != "tool.execution_complete"
        or _event_is_child_owned(ev)
        or ev.get("ephemeral") is True
    ):
        return None
    data = ev.get("data")
    if not isinstance(data, dict):
        return None
    call_id = data.get("toolCallId")
    if not isinstance(call_id, str) or not call_id:
        return None
    return call_id, data.get("success") is True


def successful_tool_complete_call_id(ev: dict[str, Any]) -> str | None:
    """Return ``toolCallId`` if ``ev`` is a successful root ``tool.execution_complete``."""
    done = durable_root_tool_complete(ev)
    if done is None or not done[1]:
        return None
    return done[0]


def extract_asset_ids(raw: bytes) -> tuple[str, ...]:
    """Return any ``assetId`` references found in a raw JSON event line."""
    if b'"assetId"' not in raw or b'"session.binary_asset"' in raw:
        return ()
    return tuple(m.group(1).decode("utf-8", errors="ignore") for m in _ASSET_ID_RE.finditer(raw))


@dataclass
class _SingleWitness:
    token: int
    raw_len: int
    asset_ids: tuple[str, ...] = ()


@dataclass
class _PairWitness:
    start_token: int
    complete_token: int
    total_len: int
    asset_ids: tuple[str, ...] = ()


@dataclass
class PostClearWitnessTracker:
    """Bounded-memory tracker for post-clear CAR witness events.

    Snapshots pre-boundary candidates whenever a later compaction boundary is
    reached so selected witnesses are guaranteed to lie strictly in
    ``(last_clear_idx, boundary_idx)`` whenever the active tail lacks them.
    """

    has_clear: bool = False
    last_clear_has_initial_message: bool = False

    _current_user: _SingleWitness | None = None
    _current_human_user: _SingleWitness | None = None
    _current_tool_pair: _PairWitness | None = None
    _current_open_tools: dict[str, _SingleWitness] = field(default_factory=dict)

    _boundary_user: _SingleWitness | None = None
    _boundary_human_user: _SingleWitness | None = None
    _boundary_tool_pair: _PairWitness | None = None
    _boundary_open_tools: dict[str, _SingleWitness] = field(default_factory=dict)
    _straddling_start: _SingleWitness | None = None

    tail_has_qualifying_user: bool = False
    tail_has_rollover_progress: bool = False
    _tail_open_tools: dict[str, bool] = field(default_factory=dict)

    def needs_tool_parsing(self) -> bool:
        """Return ``True`` when Pass 1 needs to inspect ``tool.execution_*`` lines."""
        if not self.has_clear or not self.last_clear_has_initial_message:
            return False
        if self.tail_has_rollover_progress and self._current_human_user is not None:
            return False
        return True

    def on_context_cleared(self, *, has_initial_message: bool) -> None:
        self.has_clear = True
        self.last_clear_has_initial_message = has_initial_message
        self._current_user = None
        self._current_human_user = None
        self._current_tool_pair = None
        self._current_open_tools.clear()
        self._boundary_user = None
        self._boundary_human_user = None
        self._boundary_tool_pair = None
        self._boundary_open_tools.clear()
        self._straddling_start = None
        self.tail_has_qualifying_user = False
        self.tail_has_rollover_progress = False
        self._tail_open_tools.clear()

    def on_compaction_boundary(self) -> None:
        if not self.has_clear:
            return
        self._boundary_user = self._current_user
        self._boundary_human_user = self._current_human_user
        self._boundary_tool_pair = self._current_tool_pair
        self._boundary_open_tools = dict(self._current_open_tools)
        self._straddling_start = None
        self.tail_has_qualifying_user = False
        self.tail_has_rollover_progress = False
        self._tail_open_tools.clear()

    def observe_event(
        self,
        token: int,
        ev: dict[str, Any],
        raw_len: int,
        asset_ids: tuple[str, ...] = (),
    ) -> None:
        if not self.has_clear:
            return
        t = ev.get("type")
        if t == "user.message":
            if is_qualifying_post_clear_user_message(ev):
                self.tail_has_qualifying_user = True
                if self._current_user is None or raw_len < self._current_user.raw_len:
                    self._current_user = _SingleWitness(token, raw_len, asset_ids)
            if is_human_directed_user_message(ev):
                self.tail_has_rollover_progress = True
                self._tail_open_tools.clear()
                if self._current_human_user is None or raw_len < self._current_human_user.raw_len:
                    self._current_human_user = _SingleWitness(token, raw_len, asset_ids)
                self._current_open_tools.clear()
            return

        if not self.last_clear_has_initial_message:
            return

        if t == "tool.execution_start":
            call_id = non_bookkeeping_tool_call_id(ev)
            if call_id is None:
                return
            if (
                self._current_human_user is None
                and len(self._current_open_tools) < _MAX_TRACKED_OPEN_TOOLS
            ):
                self._current_open_tools[call_id] = _SingleWitness(token, raw_len, asset_ids)
            if (
                not self.tail_has_rollover_progress
                and len(self._tail_open_tools) < _MAX_TRACKED_OPEN_TOOLS
            ):
                self._tail_open_tools[call_id] = True
        elif t == "tool.execution_complete":
            done = durable_root_tool_complete(ev)
            if done is None:
                return
            call_id, succeeded = done
            # Always evict matching starts on every durable root completion so
            # failed tool calls cannot saturate the bounded open-tool maps.
            tail_matched = self._tail_open_tools.pop(call_id, False)
            straddling = self._boundary_open_tools.pop(call_id, None)
            start = self._current_open_tools.pop(call_id, None)
            if not succeeded:
                return
            if tail_matched:
                self.tail_has_rollover_progress = True
                self._tail_open_tools.clear()
            if straddling is not None and (
                self._straddling_start is None
                or straddling.raw_len < self._straddling_start.raw_len
            ):
                self._straddling_start = straddling
            if start is not None:
                total_len = start.raw_len + raw_len
                if (
                    self._current_tool_pair is None
                    or total_len < self._current_tool_pair.total_len
                ):
                    merged_assets = start.asset_ids + asset_ids
                    self._current_tool_pair = _PairWitness(
                        start.token, token, total_len, merged_assets
                    )

    def select_pre_boundary_witnesses(self) -> tuple[list[int], set[str]]:
        """Return ``(witness_tokens, referenced_asset_ids)`` needed before ``boundary_idx``."""
        if not self.has_clear:
            return [], set()
        need_hint = not self.tail_has_qualifying_user
        need_progress = self.last_clear_has_initial_message and not self.tail_has_rollover_progress
        tokens: list[int] = []
        assets: set[str] = set()

        if need_progress:
            if self._boundary_human_user is not None:
                tokens.append(self._boundary_human_user.token)
                assets.update(self._boundary_human_user.asset_ids)
                need_hint = False
            elif self._straddling_start is not None:
                # Its matching successful completion already survives in the active tail.
                tokens.append(self._straddling_start.token)
                assets.update(self._straddling_start.asset_ids)
            elif self._boundary_tool_pair is not None:
                tokens.append(self._boundary_tool_pair.start_token)
                tokens.append(self._boundary_tool_pair.complete_token)
                assets.update(self._boundary_tool_pair.asset_ids)

        if need_hint and self._boundary_user is not None:
            if self._boundary_user.token not in tokens:
                tokens.append(self._boundary_user.token)
                assets.update(self._boundary_user.asset_ids)

        tokens.sort()
        return tokens, assets

    def select_archived_witnesses(
        self,
        *,
        head_has_qualifying_user: bool,
        head_has_rollover_progress: bool,
    ) -> tuple[list[int], set[str]]:
        """Select minimal witnesses from the archived chain when repairing an existing head."""
        if not self.has_clear:
            return [], set()
        need_hint = not head_has_qualifying_user
        need_progress = self.last_clear_has_initial_message and not head_has_rollover_progress
        tokens: list[int] = []
        assets: set[str] = set()

        if need_progress:
            if self._current_human_user is not None:
                tokens.append(self._current_human_user.token)
                assets.update(self._current_human_user.asset_ids)
                need_hint = False
            elif self._current_tool_pair is not None:
                tokens.append(self._current_tool_pair.start_token)
                tokens.append(self._current_tool_pair.complete_token)
                assets.update(self._current_tool_pair.asset_ids)

        if need_hint and self._current_user is not None:
            if self._current_user.token not in tokens:
                tokens.append(self._current_user.token)
                assets.update(self._current_user.asset_ids)

        tokens.sort()
        return tokens, assets


def _parse_non_negative_int(value: Any, field_name: str, cp_path: Path) -> int:
    if type(value) is not int or value < 0:
        raise RecoveryParityError(
            f"recovery checkpoint {cp_path.name} has invalid {field_name}: {value!r}"
        )
    return value


def inspect_recovery_checkpoints(
    session_dir: Path,
    session_id: str,
) -> RecoveryWindowState:
    """Inspect plain ``recovery/agents/*/checkpoint.json`` files safely (fail-closed)."""
    recovery_dir = session_dir / "recovery"
    try:
        rec_mode = recovery_dir.lstat().st_mode
    except FileNotFoundError:
        return RecoveryWindowState()
    except OSError as exc:
        raise RecoveryParityError(f"cannot stat recovery directory: {exc}") from exc
    if is_link_or_reparse(recovery_dir, rec_mode) or not is_plain_directory(recovery_dir):
        raise RecoveryParityError("recovery directory is not a plain directory")

    agents_dir = recovery_dir / "agents"
    try:
        agents_mode = agents_dir.lstat().st_mode
    except FileNotFoundError:
        return RecoveryWindowState()
    except OSError as exc:
        raise RecoveryParityError(f"cannot stat recovery/agents directory: {exc}") from exc
    if is_link_or_reparse(agents_dir, agents_mode) or not is_plain_directory(agents_dir):
        raise RecoveryParityError("recovery/agents directory is not a plain directory")

    root_records: list[RecoveryRecordSummary] = []
    subagent_records: list[RecoveryRecordSummary] = []

    try:
        entries = sorted(agents_dir.iterdir(), key=lambda p: p.name)
    except OSError as exc:
        raise RecoveryParityError(f"cannot list recovery/agents directory: {exc}") from exc

    for entry in entries:
        try:
            entry_mode = entry.lstat().st_mode
        except OSError as exc:
            raise RecoveryParityError(
                f"cannot stat recovery agent entry {entry.name}: {exc}"
            ) from exc
        if is_link_or_reparse(entry, entry_mode):
            raise RecoveryParityError(
                f"recovery agent entry {entry.name} is a symlink or reparse point"
            )
        if not is_plain_directory(entry):
            continue

        cp_path = entry / "checkpoint.json"
        try:
            cp_stat = cp_path.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise RecoveryParityError(
                f"cannot stat recovery/agents/{entry.name}/checkpoint.json: {exc}"
            ) from exc

        if is_link_or_reparse(cp_path, cp_stat.st_mode) or not journal_chain.is_plain_segment(
            cp_path
        ):
            raise RecoveryParityError(
                f"recovery/agents/{entry.name}/checkpoint.json is not a plain file"
            )
        if cp_stat.st_size > MAX_CHECKPOINT_JSON_BYTES:
            raise RecoveryParityError(
                f"recovery/agents/{entry.name}/checkpoint.json exceeds size limit "
                f"({cp_stat.st_size} > {MAX_CHECKPOINT_JSON_BYTES})"
            )

        try:
            with open(cp_path, "rb") as fh:
                raw = fh.read(MAX_CHECKPOINT_JSON_BYTES + 1)
        except OSError as exc:
            raise RecoveryParityError(
                f"failed reading recovery/agents/{entry.name}/checkpoint.json: {exc}"
            ) from exc
        if len(raw) > MAX_CHECKPOINT_JSON_BYTES:
            raise RecoveryParityError(
                f"recovery/agents/{entry.name}/checkpoint.json exceeds size limit"
            )

        try:
            record = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise RecoveryParityError(
                f"invalid JSON in recovery/agents/{entry.name}/checkpoint.json: {exc}"
            ) from exc
        if not isinstance(record, dict):
            raise RecoveryParityError(
                f"recovery/agents/{entry.name}/checkpoint.json must be a JSON object"
            )

        agent_sid = record.get("agent_session_id")
        if not isinstance(agent_sid, str) or not agent_sid:
            if entry.name == session_id or "writer_window" in record or "binding" in record:
                raise RecoveryParityError(
                    f"recovery/agents/{entry.name}/checkpoint.json missing valid agent_session_id"
                )
            continue

        is_root = agent_sid == session_id
        writer_window = 0
        if "writer_window" in record and record["writer_window"] is not None:
            writer_window = _parse_non_negative_int(
                record["writer_window"], "writer_window", cp_path
            )

        source_window: int | None = None
        binding = record.get("binding")
        if binding is not None:
            if not isinstance(binding, dict):
                raise RecoveryParityError(
                    f"recovery/agents/{entry.name}/checkpoint.json has non-object binding"
                )
            if "source_window" in binding and binding["source_window"] is not None:
                source_window = _parse_non_negative_int(
                    binding["source_window"], "binding.source_window", cp_path
                )

        summary = RecoveryRecordSummary(
            agent_dir=entry.name,
            agent_session_id=agent_sid,
            is_root=is_root,
            writer_window=writer_window,
            source_window=source_window,
        )
        if is_root:
            root_records.append(summary)
        else:
            subagent_records.append(summary)

    return RecoveryWindowState(
        root_records=tuple(root_records),
        subagent_records=tuple(subagent_records),
    )


def count_head_window_events(events_path: Path) -> tuple[int, int]:
    """Count ``(durable_root_context_cleared, durable_root_compaction_complete)`` in a head."""
    clears = 0
    compactions = 0
    with open(events_path, "rb") as fh:
        for raw in fh:
            if (
                b'"session.context_cleared"' not in raw
                and b'"session.compaction_complete"' not in raw
            ):
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if is_durable_root_context_cleared(ev):
                clears += 1
            elif is_durable_root_compaction_complete(ev):
                compactions += 1
    return clears, compactions


def verify_head_recovery_parity(
    events_path: Path,
    session_dir: Path,
    session_id: str,
    *,
    recovery_state: RecoveryWindowState | None = None,
) -> tuple[int, int, int]:
    """Verify ``events_path`` meets native recovery window requirements.

    Returns ``(head_clears, head_compactions, required_root_window)``.
    Raises :class:`RecoveryParityError` if the head's durable root
    ``session.context_cleared`` count is below ``required_root_window``.
    """
    state = (
        recovery_state
        if recovery_state is not None
        else inspect_recovery_checkpoints(session_dir, session_id)
    )
    head_clears, head_compactions = count_head_window_events(events_path)
    required = state.required_root_window
    if head_clears < required:
        raise RecoveryParityError(
            f"standalone head durable root session.context_cleared count ({head_clears}) "
            f"is below recovery checkpoint required window ({required}); "
            f"run 'session-sync chunk-events --repair --session {session_id} --apply' "
            f"to recover missing window markers"
        )
    return head_clears, head_compactions, required


def journal_history_digest(session_dir: Path) -> tuple[str, int]:
    """Return ``(sha256_hex, line_count)`` of ``journal_chain.iter_session_history``."""
    digest = hashlib.sha256()
    line_count = 0
    for hline in journal_chain.iter_session_history(session_dir):
        digest.update(hline.encode("utf-8"))
        line_count += 1
    return digest.hexdigest(), line_count
