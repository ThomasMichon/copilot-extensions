"""Bounded, incremental observation and persistence of Copilot session model state.

Tracks each session's last-known model, reasoning effort, Fusion tier, and
context tier across mid-session ``/model`` switches and explicit launch flags,
so Resume re-expresses the conversation's actual model selection on the CLI
instead of letting Copilot reset back to a default model.

Performance contract:
  ``events.jsonl`` can exceed 1 GB on long-lived sessions. This module never
  reads a large file linearly on every launch or ``sessionEnd`` hook:
  - A tiny size-keyed sidecar (``.aw-model.json``) beside ``events.jsonl``
    makes unchanged sessions O(1) and grown sessions O(appended bytes).
  - Uncached files above ``_MAX_FULL_SCAN_BYTES`` use a bounded head+tail
    binary pre-filter scan so even a 2 GB legacy file resolves in a few
    milliseconds.
  - Subagent ``session.model_change`` events (non-empty top-level ``agentId``
    or ``data.source == "agent"``) are ignored so subagent models never
    overwrite the main conversation's selection.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_MODEL_SIDECAR = ".aw-model.json"
_SIDECAR_VERSION = 1
_MAX_FULL_SCAN_BYTES = 16 * 1024 * 1024
_HEAD_SCAN_BYTES = 1 * 1024 * 1024
_TAIL_SCAN_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 256 * 1024

_EVENT_MARKERS = (
    b'"session.start"',
    b'"session.resume"',
    b'"session.model_change"',
)

_YAML_KEYS = (
    ("model", "last_model"),
    ("reasoning_effort", "last_effort"),
    ("fusion_tier", "last_fusion_tier"),
    ("context_tier", "last_context_tier"),
)

_CLI_FLAG_TO_FIELD = {
    "--model": "model",
    "--reasoning-effort": "reasoning_effort",
    "--fusion-tier": "fusion_tier",
    "--context": "context_tier",
}


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def _is_fusion_model(model: str | None) -> bool:
    if model is None:
        return True
    lowered = model.lower()
    return lowered == "auto" or lowered.startswith("fusion") or lowered.startswith("hydrafusion")


def _flag_value(passthrough: Sequence[str], flag: str) -> tuple[bool, str | None]:
    """Return ``(present, value)`` for ``flag`` in ``passthrough`` (bare or ``=`` form)."""
    prefix = flag + "="
    for idx, arg in enumerate(passthrough):
        if arg == flag:
            val = _clean(passthrough[idx + 1]) if idx + 1 < len(passthrough) else None
            return True, val
        if arg.startswith(prefix):
            return True, _clean(arg[len(prefix):])
    return False, None


@dataclass(frozen=True)
class SessionModelSelection:
    """Last-known model / effort / Fusion / context selection for one session or worktree."""

    model: str | None = None
    reasoning_effort: str | None = None
    fusion_tier: str | None = None
    context_tier: str | None = None

    def is_empty(self) -> bool:
        return not (
            self.model or self.reasoning_effort or self.fusion_tier or self.context_tier
        )

    def to_yaml_fields(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for attr, key in _YAML_KEYS:
            value = _clean(getattr(self, attr))
            if value is not None:
                out[key] = value
        return out

    def merge_fallback(self, fallback: SessionModelSelection | None) -> SessionModelSelection:
        """Fill unset fields from *fallback* without mixing model-specific settings."""
        if fallback is None or fallback.is_empty():
            return self
        same_or_unset_model = (
            self.model is None or fallback.model is None or self.model == fallback.model
        )
        model = self.model or fallback.model
        effort = self.reasoning_effort or (
            fallback.reasoning_effort if same_or_unset_model else None
        )
        fusion = self.fusion_tier or (fallback.fusion_tier if same_or_unset_model else None)
        if fusion is not None and not _is_fusion_model(model):
            fusion = None
        context = self.context_tier or fallback.context_tier
        return SessionModelSelection(
            model=model,
            reasoning_effort=effort,
            fusion_tier=fusion,
            context_tier=context,
        )

    def to_cli_flags(self, passthrough: Sequence[str]) -> list[str]:
        """Re-express this selection as Copilot CLI flags without overriding caller flags."""
        flags: list[str] = []
        model_present, caller_model = _flag_value(passthrough, "--model")
        model_overridden_to_different = (
            model_present
            and self.model is not None
            and caller_model is not None
            and caller_model != self.model
        )
        if self.model and not model_present:
            flags.extend(["--model", self.model])
        effort_present, _ = _flag_value(passthrough, "--reasoning-effort")
        if self.reasoning_effort and not effort_present and not model_overridden_to_different:
            flags.extend(["--reasoning-effort", self.reasoning_effort])
        fusion_present, _ = _flag_value(passthrough, "--fusion-tier")
        effective_model = caller_model if model_present else self.model
        if (
            self.fusion_tier
            and not fusion_present
            and not model_overridden_to_different
            and _is_fusion_model(effective_model)
        ):
            flags.extend(["--fusion-tier", self.fusion_tier])
        context_present, _ = _flag_value(passthrough, "--context")
        if self.context_tier and not context_present:
            flags.extend(["--context", self.context_tier])
        return flags


def from_mapping(raw: object) -> SessionModelSelection | None:
    """Parse ``last_model`` / ``last_effort`` / ``last_fusion_tier`` / ``last_context_tier``."""
    if not isinstance(raw, Mapping):
        return None
    selection = SessionModelSelection(
        model=_clean(raw.get("last_model")),
        reasoning_effort=_clean(raw.get("last_effort")),
        fusion_tier=_clean(raw.get("last_fusion_tier")),
        context_tier=_clean(raw.get("last_context_tier")),
    )
    return None if selection.is_empty() else selection


def yaml_fields(selection: SessionModelSelection | None) -> dict[str, str]:
    """Return omitted-when-empty YAML fields for a ``SessionEntry`` or ``WorktreeRecord``."""
    return selection.to_yaml_fields() if selection is not None else {}


def selection_from_cli_args(args: Sequence[str]) -> SessionModelSelection | None:
    """Extract explicit ``--model``/``--reasoning-effort``/``--fusion-tier``/``--context``."""
    values: dict[str, str | None] = {
        "model": None,
        "reasoning_effort": None,
        "fusion_tier": None,
        "context_tier": None,
    }
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            break
        flag, sep, rest = token.partition("=")
        field_name = _CLI_FLAG_TO_FIELD.get(flag)
        if field_name is not None:
            if sep:
                val = _clean(rest)
                idx += 1
            elif idx + 1 < len(args):
                val = _clean(args[idx + 1])
                idx += 2
            else:
                idx += 1
                continue
            if val is not None:
                values[field_name] = val
            continue
        idx += 1
    selection = SessionModelSelection(
        model=values["model"],
        reasoning_effort=values["reasoning_effort"],
        fusion_tier=values["fusion_tier"],
        context_tier=values["context_tier"],
    )
    return None if selection.is_empty() else selection


def add_model_args(parser: argparse.ArgumentParser) -> None:
    """Add optional model-pin seeding flags to ``create``."""
    parser.add_argument(
        "--model", dest="seed_model", default=None,
        help="Seed initial Copilot model for this worktree",
    )
    parser.add_argument(
        "--reasoning-effort", dest="seed_reasoning_effort", default=None,
        help="Seed initial reasoning effort level",
    )
    parser.add_argument(
        "--fusion-tier", dest="seed_fusion_tier", default=None,
        help="Seed initial Fusion tier",
    )
    parser.add_argument(
        "--context", dest="seed_context_tier", default=None,
        help="Seed initial context window tier",
    )


def cli_args_from_namespace(args: argparse.Namespace) -> list[str]:
    """Collect explicit model-seeding flags from a parsed ``create`` namespace."""
    out: list[str] = []
    for attr, flag in (
        ("seed_model", "--model"),
        ("seed_reasoning_effort", "--reasoning-effort"),
        ("seed_fusion_tier", "--fusion-tier"),
        ("seed_context_tier", "--context"),
    ):
        value = _clean(getattr(args, attr, None))
        if value is not None:
            out.extend([flag, value])
    return out


def extract_resume_session_id(passthrough: Sequence[str]) -> str | None:
    """Extract a valid session ID from ``--resume`` / ``-r`` in ``passthrough`` if present."""
    from . import sessions

    for idx, token in enumerate(passthrough):
        if token == "--":
            break
        if token in ("--resume", "-r"):
            if idx + 1 < len(passthrough):
                return sessions.validate_session_id(passthrough[idx + 1])
            return None
        if token.startswith("--resume="):
            return sessions.validate_session_id(token[len("--resume="):])
        if token.startswith("-r="):
            return sessions.validate_session_id(token[len("-r="):])
    return None


@dataclass
class _MutableState:
    model: str | None = None
    reasoning_effort: str | None = None
    fusion_tier: str | None = None
    context_tier: str | None = None

    def freeze(self) -> SessionModelSelection:
        fusion = self.fusion_tier if _is_fusion_model(self.model) else None
        return SessionModelSelection(
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            fusion_tier=fusion,
            context_tier=self.context_tier,
        )


def _apply_event(state: _MutableState, ev: Mapping[str, object]) -> None:
    """Fold one Copilot CLI event into *state*, skipping subagent model events."""
    typ = ev.get("type")
    if typ not in ("session.start", "session.resume", "session.model_change"):
        return
    if _clean(ev.get("agentId")) is not None:
        return
    raw_data = ev.get("data")
    if not isinstance(raw_data, Mapping):
        return
    if typ == "session.model_change" and _clean(raw_data.get("source")) == "agent":
        return

    model_key = "newModel" if typ == "session.model_change" else "selectedModel"
    new_model = _clean(raw_data.get(model_key))
    effort = _clean(raw_data.get("reasoningEffort"))
    fusion = _clean(raw_data.get("fusionTier"))
    context = _clean(raw_data.get("contextTier"))

    if new_model is not None:
        if state.model is not None and new_model != state.model:
            state.reasoning_effort = effort
            state.fusion_tier = fusion if _is_fusion_model(new_model) else None
        else:
            if effort is not None:
                state.reasoning_effort = effort
            if fusion is not None and _is_fusion_model(new_model):
                state.fusion_tier = fusion
        state.model = new_model
    else:
        if effort is not None:
            state.reasoning_effort = effort
        if fusion is not None and _is_fusion_model(state.model):
            state.fusion_tier = fusion

    if context is not None:
        state.context_tier = context


def _scan_stream_range(
    fh: Any, start: int, end: int, state: _MutableState, *, align_start: bool = False,
) -> None:
    """Scan ``[start, end)`` of an open binary ``events.jsonl`` file into *state*."""
    if end <= start:
        return
    fh.seek(start)
    remaining = end - start
    if align_start and start > 0:
        discard = fh.readline(min(remaining, _CHUNK_BYTES))
        remaining -= len(discard)
        if remaining <= 0:
            return

    leftover = b""
    while remaining > 0:
        chunk = fh.read(min(_CHUNK_BYTES, remaining))
        if not chunk:
            break
        remaining -= len(chunk)
        buf = leftover + chunk
        lines = buf.split(b"\n")
        leftover = lines.pop()
        for raw_line in lines:
            if not raw_line or not any(marker in raw_line for marker in _EVENT_MARKERS):
                continue
            try:
                ev = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(ev, dict):
                _apply_event(state, ev)
    if leftover and any(marker in leftover for marker in _EVENT_MARKERS):
        try:
            ev = json.loads(leftover.decode("utf-8", errors="replace"))
        except ValueError:
            return
        if isinstance(ev, dict):
            _apply_event(state, ev)


def _read_sidecar(path: Path) -> tuple[int, _MutableState] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(raw, dict) or raw.get("v") != _SIDECAR_VERSION:
        return None
    offset = raw.get("offset")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return None
    return offset, _MutableState(
        model=_clean(raw.get("model")),
        reasoning_effort=_clean(raw.get("reasoning_effort")),
        fusion_tier=_clean(raw.get("fusion_tier")),
        context_tier=_clean(raw.get("context_tier")),
    )


def _write_sidecar(path: Path, offset: int, selection: SessionModelSelection) -> None:
    payload = {
        "v": _SIDECAR_VERSION,
        "offset": offset,
        "model": selection.model,
        "reasoning_effort": selection.reasoning_effort,
        "fusion_tier": selection.fusion_tier,
        "context_tier": selection.context_tier,
    }
    try:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def read_session_model_selection(session_id: str | None) -> SessionModelSelection:
    """Return the latest main-session model selection from ``events.jsonl`` (bounded/cached)."""
    from . import sessions

    valid_id = sessions.validate_session_id(session_id)
    if valid_id is None:
        return SessionModelSelection()
    session_dir = sessions._session_state_dir() / valid_id
    events_file = session_dir / "events.jsonl"
    try:
        size = events_file.stat().st_size
    except OSError:
        return SessionModelSelection()
    if size <= 0:
        return SessionModelSelection()

    sidecar = session_dir / _MODEL_SIDECAR
    cached = _read_sidecar(sidecar)
    if cached is not None:
        cached_offset, state = cached
        if cached_offset == size:
            return state.freeze()
        if 0 < cached_offset < size:
            try:
                with events_file.open("rb") as fh:
                    delta = size - cached_offset
                    if delta <= _MAX_FULL_SCAN_BYTES:
                        _scan_stream_range(fh, cached_offset, size, state)
                    else:
                        _scan_stream_range(
                            fh, max(cached_offset, size - _TAIL_SCAN_BYTES), size, state,
                            align_start=True,
                        )
            except OSError:
                return state.freeze()
            frozen = state.freeze()
            _write_sidecar(sidecar, size, frozen)
            return frozen

    state = _MutableState()
    try:
        with events_file.open("rb") as fh:
            if size <= _MAX_FULL_SCAN_BYTES:
                _scan_stream_range(fh, 0, size, state)
            else:
                _scan_stream_range(fh, 0, _HEAD_SCAN_BYTES, state)
                _scan_stream_range(fh, size - _TAIL_SCAN_BYTES, size, state, align_start=True)
    except OSError:
        return SessionModelSelection()
    frozen = state.freeze()
    _write_sidecar(sidecar, size, frozen)
    return frozen


def record_selection(
    record: object, session_id: str | None = None,
) -> SessionModelSelection | None:
    """Resolve persisted model selection from *record* (session entry -> worktree seed)."""
    if record is None:
        return None
    entry_sel: SessionModelSelection | None = None
    if session_id:
        for entry in getattr(record, "sessions", None) or ():
            if getattr(entry, "session_id", None) == session_id:
                candidate = getattr(entry, "model_selection", None)
                if isinstance(candidate, SessionModelSelection) and not candidate.is_empty():
                    entry_sel = candidate
                break
    wt_sel = getattr(record, "model_selection", None)
    if not isinstance(wt_sel, SessionModelSelection) or wt_sel.is_empty():
        wt_sel = None
    if entry_sel is not None:
        return entry_sel.merge_fallback(wt_sel)
    return wt_sel


def resolve_resume_selection(
    resume_session: str | None,
    *,
    persisted: SessionModelSelection | None = None,
) -> SessionModelSelection:
    """Combine live ``events.jsonl`` observation with persisted record selection."""
    observed = (
        read_session_model_selection(resume_session)
        if resume_session else SessionModelSelection()
    )
    return observed.merge_fallback(persisted)


def merge_selection_into_target(target: Any, current: Any) -> None:
    """Preserve an on-disk ``model_selection`` when a stale writer's copy has none."""
    if getattr(target, "model_selection", None) is None and current is not None:
        current_sel = getattr(current, "model_selection", None)
        if isinstance(current_sel, SessionModelSelection) and not current_sel.is_empty():
            target.model_selection = current_sel


def serialize_record_fields(record: Any, scalar_fn: Any) -> str:
    """Emit omitted-when-empty ``last_*`` model YAML lines for *record*."""
    fields = yaml_fields(getattr(record, "model_selection", None))
    return "".join(f"{key}: {scalar_fn(val)}\n" for key, val in fields.items())

