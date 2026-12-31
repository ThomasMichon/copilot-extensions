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
    "--effort": "reasoning_effort",
    "--fusion-tier": "fusion_tier",
    "--context": "context_tier",
}

# Exact CLI grammar rules verified against copilot-agent-runtime
# (src/native/cli/args/src/grammar.rs + api_cli_configuration.rs):
# - `--fusion-tier` synthesizes `cliAutoTier`, which is rejected unless the
#   effective model selects Auto (`auto` or `fusion`), and conflicts with
#   `--auto-tier` and remote/headless/server/ACP launch flags.
# - Value-constrained options reject unknown values at CLI argument parse time.
VALID_REASONING_EFFORTS = frozenset({
    "none", "minimal", "low", "medium", "high", "xhigh", "max",
})
VALID_FUSION_TIERS = frozenset({"standard", "high", "max"})
VALID_CONTEXT_TIERS = frozenset({"default", "long_context"})
FUSION_TIER_CONFLICT_FLAGS = frozenset({
    "--auto-tier",
    "--server",
    "--headless",
    "--acp",
    "--ahp-host",
    "--environment-host",
    "--connect",
    "--cloud",
    "--ahp",
    "--environment",
    "--environment-id",
})


def _clean(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def is_auto_model(model: str | None) -> bool:
    """True when *model* selects Copilot's Auto/Fusion routing (`auto` or `fusion`)."""
    cleaned = _clean(model)
    return cleaned is not None and cleaned.lower() in ("auto", "fusion")


def _is_fusion_model(model: str | None) -> bool:
    return is_auto_model(model)


def _iter_native_flags(args: Sequence[str]) -> list[tuple[str, str | None]]:
    """Parse native Copilot options operand-aware, skipping values of other options."""
    from agent_remote_driver.native_arguments import VALUE_OPTIONS

    value_flags = VALUE_OPTIONS | {"-C", "--effort"}
    optional_value_flags = {"--resume", "-r"}
    parsed: list[tuple[str, str | None]] = []
    idx = 0
    while idx < len(args):
        token = args[idx]
        if token == "--":
            break
        if not token.startswith("-"):
            idx += 1
            continue
        flag, sep, rest = token.partition("=")
        if sep:
            parsed.append((flag, _clean(rest)))
            idx += 1
            continue
        if flag in optional_value_flags:
            if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
                parsed.append((flag, _clean(args[idx + 1])))
                idx += 2
            else:
                parsed.append((flag, None))
                idx += 1
            continue
        if flag in value_flags:
            val = _clean(args[idx + 1]) if idx + 1 < len(args) else None
            parsed.append((flag, val))
            idx += 2 if idx + 1 < len(args) else 1
            continue
        parsed.append((flag, None))
        idx += 1
    return parsed


def flag_present(passthrough: Sequence[str], flag: str) -> bool:
    """True when *flag* appears as an actual option (not as another option's value)."""
    return any(name == flag for name, _ in _iter_native_flags(passthrough))


def effort_flag_present(passthrough: Sequence[str]) -> bool:
    """True when ``--reasoning-effort`` or its ``--effort`` alias is already present."""
    return any(
        name in ("--reasoning-effort", "--effort")
        for name, _ in _iter_native_flags(passthrough)
    )


def fusion_tier_allowed(effective_model: str | None, passthrough: Sequence[str]) -> bool:
    """True when injecting ``--fusion-tier`` produces a valid Copilot CLI startup config."""
    if not _is_fusion_model(effective_model):
        return False
    present = {name for name, _ in _iter_native_flags(passthrough)}
    if "--fusion-tier" in present:
        return False
    return not (present & FUSION_TIER_CONFLICT_FLAGS)


def _flag_value(passthrough: Sequence[str], flag: str) -> tuple[bool, str | None]:
    """Return ``(present, value)`` for *flag* in *passthrough* (operand-aware)."""
    found = False
    latest: str | None = None
    for name, val in _iter_native_flags(passthrough):
        if name == flag:
            found = True
            latest = val
    return found, latest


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
        if fusion is not None and model is not None and not _is_fusion_model(model):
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
        if (
            self.reasoning_effort in VALID_REASONING_EFFORTS
            and not effort_flag_present(passthrough)
            and not model_overridden_to_different
        ):
            flags.extend(["--reasoning-effort", self.reasoning_effort])
        effective_model = caller_model if model_present else self.model
        if (
            self.fusion_tier in VALID_FUSION_TIERS
            and not model_overridden_to_different
            and fusion_tier_allowed(effective_model, passthrough)
        ):
            flags.extend(["--fusion-tier", self.fusion_tier])
        context_present, _ = _flag_value(passthrough, "--context")
        if self.context_tier in VALID_CONTEXT_TIERS and not context_present:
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
    for flag, val in _iter_native_flags(args):
        field_name = _CLI_FLAG_TO_FIELD.get(flag)
        if field_name is not None and val is not None:
            values[field_name] = val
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


def native_option_args(command: Sequence[str], *, passthrough_start: int) -> list[str]:
    """Return boundary-aware native Copilot args (with values), excluding setup/shell slots."""
    from pathlib import PureWindowsPath
    from typing import cast

    from agent_remote_driver.native_arguments import VALUE_OPTIONS

    from . import native_arguments as _na
    from . import process_launcher as _pl

    normalized: int | None = cast(Any, _pl)._normalized_setup_index(command)
    if normalized is not None:
        index = normalized + 1
    elif command and PureWindowsPath(command[0]).stem.casefold() == "bash" and (
        script := cast(Any, _na).bash_command_index(command, limit=passthrough_start)
    ) is not None:
        index = int(script) + 2 if passthrough_start > int(script) + 1 else int(script) + 1
    else:
        index = next(
            (
                i + 1 for i, arg in enumerate(command[:passthrough_start])
                if PureWindowsPath(arg).stem.casefold() == "copilot"
            ),
            1,
        )
    result: list[str] = []
    while index < len(command) and command[index] != "--":
        arg = command[index]
        if normalized is not None and (
            arg.casefold() in _na.SETUP_VALUE_OPTIONS or arg.casefold() == "-executiondirectory"
        ):
            index += 2
            continue
        if arg in VALUE_OPTIONS or arg == "-C":
            result.append(arg)
            if index + 1 < len(command):
                result.append(command[index + 1])
            index += 2
        else:
            result.append(arg)
            index += 1
    return result


def extract_resume_session_id(passthrough: Sequence[str]) -> str | None:
    """Extract a valid session ID from ``--resume`` / ``-r`` in ``passthrough`` if present."""
    from . import sessions

    for flag, val in _iter_native_flags(passthrough):
        if flag in ("--resume", "-r") and val is not None:
            return sessions.validate_session_id(val)
    return None


@dataclass(frozen=True)
class SessionModelObservation:
    """Observed session model state plus whether a skipped gap made it uncertain."""

    selection: SessionModelSelection = SessionModelSelection()
    uncertain: bool = False


@dataclass
class _MutableState:
    model: str | None = None
    reasoning_effort: str | None = None
    fusion_tier: str | None = None
    context_tier: str | None = None
    uncertain: bool = False

    def freeze(self) -> SessionModelSelection:
        if self.uncertain:
            return SessionModelSelection()
        fusion = (
            self.fusion_tier
            if self.model is None or _is_fusion_model(self.model)
            else None
        )
        return SessionModelSelection(
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            fusion_tier=fusion,
            context_tier=self.context_tier,
        )


def _apply_event(state: _MutableState, ev: Mapping[str, object]) -> bool:
    """Fold one Copilot CLI event into *state*; return True when a main model event applied."""
    typ = ev.get("type")
    if typ not in ("session.start", "session.resume", "session.model_change"):
        return False
    if _clean(ev.get("agentId")) is not None:
        return False
    raw_data = ev.get("data")
    if not isinstance(raw_data, Mapping):
        return False
    if typ == "session.model_change" and _clean(raw_data.get("source")) == "agent":
        return False

    model_key = "newModel" if typ == "session.model_change" else "selectedModel"
    new_model = _clean(raw_data.get(model_key))
    effort = _clean(raw_data.get("reasoningEffort"))
    fusion = _clean(raw_data.get("fusionTier"))
    context = _clean(raw_data.get("contextTier"))
    saw_model = new_model is not None

    if new_model is not None:
        if state.uncertain or (state.model is not None and new_model != state.model):
            state.reasoning_effort = effort
            state.fusion_tier = fusion if _is_fusion_model(new_model) else None
        else:
            if effort is not None:
                state.reasoning_effort = effort
            if fusion is not None and _is_fusion_model(new_model):
                state.fusion_tier = fusion
        state.model = new_model
        state.uncertain = False
    else:
        if effort is not None:
            state.reasoning_effort = effort
        if fusion is not None and (state.model is None or _is_fusion_model(state.model)):
            state.fusion_tier = fusion

    if context is not None:
        state.context_tier = context
    return saw_model


def _scan_stream_range(
    fh: Any, start: int, end: int, state: _MutableState, *, align_start: bool = False,
) -> tuple[int, bool]:
    """Scan ``[start, end)`` into *state*; return ``(checkpoint_offset, saw_model_event)``.

    Never checkpoints past a partial (unterminated/unparseable) trailing line so
    a split write is re-parsed cleanly on the next observation.
    """
    if end <= start:
        return start, False
    fh.seek(start)
    remaining = end - start
    cursor = start
    if align_start and start > 0:
        while remaining > 0:
            discard = fh.readline(min(remaining, _CHUNK_BYTES))
            if not discard:
                return cursor, False
            remaining -= len(discard)
            cursor += len(discard)
            if discard.endswith(b"\n"):
                break
        else:
            return cursor, False

    checkpoint = cursor
    saw_model = False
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
            checkpoint += len(raw_line) + 1
            if not raw_line or not any(marker in raw_line for marker in _EVENT_MARKERS):
                continue
            try:
                ev = json.loads(raw_line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if isinstance(ev, dict) and _apply_event(state, ev):
                saw_model = True
    if leftover:
        try:
            ev = json.loads(leftover.decode("utf-8", errors="replace"))
        except ValueError:
            # Partial trailing record mid-write: leave checkpoint at last '\n'.
            return checkpoint, saw_model
        if isinstance(ev, dict):
            if any(marker in leftover for marker in _EVENT_MARKERS) and _apply_event(state, ev):
                saw_model = True
            checkpoint += len(leftover)
    return checkpoint, saw_model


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
        uncertain=bool(raw.get("uncertain", False)),
    )


def _write_sidecar(path: Path, offset: int, state: _MutableState) -> None:
    frozen = state.freeze()
    payload = {
        "v": _SIDECAR_VERSION,
        "offset": offset,
        "model": frozen.model,
        "reasoning_effort": frozen.reasoning_effort,
        "fusion_tier": frozen.fusion_tier,
        "context_tier": frozen.context_tier,
        "uncertain": state.uncertain,
    }
    try:
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        return


def read_session_model_observation(session_id: str | None) -> SessionModelObservation:
    """Observe main-session model state from ``events.jsonl``, distinguishing skipped gaps."""
    from . import sessions

    valid_id = sessions.validate_session_id(session_id)
    if valid_id is None:
        return SessionModelObservation()
    session_dir = sessions._session_state_dir() / valid_id
    events_file = session_dir / "events.jsonl"
    try:
        size = events_file.stat().st_size
    except OSError:
        return SessionModelObservation()
    if size <= 0:
        return SessionModelObservation()

    sidecar = session_dir / _MODEL_SIDECAR
    cached = _read_sidecar(sidecar)
    if cached is not None:
        cached_offset, state = cached
        if cached_offset == size:
            return SessionModelObservation(state.freeze(), uncertain=state.uncertain)
        if 0 < cached_offset < size:
            try:
                with events_file.open("rb") as fh:
                    delta = size - cached_offset
                    if delta <= _MAX_FULL_SCAN_BYTES:
                        checkpoint, _saw = _scan_stream_range(fh, cached_offset, size, state)
                    else:
                        tail_state = _MutableState(uncertain=True)
                        tail_start = max(cached_offset, size - _TAIL_SCAN_BYTES)
                        checkpoint, saw = _scan_stream_range(
                            fh, tail_start, size, tail_state, align_start=True,
                        )
                        if saw:
                            state = tail_state
                        else:
                            state = _MutableState(uncertain=True)
            except OSError:
                return SessionModelObservation(state.freeze(), uncertain=state.uncertain)
            _write_sidecar(sidecar, checkpoint, state)
            return SessionModelObservation(state.freeze(), uncertain=state.uncertain)

    state = _MutableState()
    try:
        with events_file.open("rb") as fh:
            if size <= _MAX_FULL_SCAN_BYTES:
                checkpoint, _saw = _scan_stream_range(fh, 0, size, state)
            else:
                state.uncertain = True
                checkpoint, saw = _scan_stream_range(
                    fh, size - _TAIL_SCAN_BYTES, size, state, align_start=True,
                )
                if not saw:
                    state = _MutableState(uncertain=True)
    except OSError:
        return SessionModelObservation()
    _write_sidecar(sidecar, checkpoint, state)
    return SessionModelObservation(state.freeze(), uncertain=state.uncertain)


def read_session_model_selection(session_id: str | None) -> SessionModelSelection:
    """Return the latest main-session model selection from ``events.jsonl`` (bounded/cached)."""
    return read_session_model_observation(session_id).selection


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


def combine_observed_and_persisted(
    observed: SessionModelSelection,
    persisted: SessionModelSelection | None,
) -> SessionModelSelection:
    """Merge an authoritative live observation with persisted fallback.

    When *observed* carries a model, its effort and Fusion tier are authoritative
    (preserving explicit clears) while ``context_tier`` falls back to *persisted*.
    """
    if observed.model is not None:
        return SessionModelSelection(
            model=observed.model,
            reasoning_effort=observed.reasoning_effort,
            fusion_tier=observed.fusion_tier,
            context_tier=observed.context_tier or (persisted.context_tier if persisted else None),
        )
    return observed.merge_fallback(persisted)


def resolve_resume_selection(
    resume_session: str | None,
    *,
    persisted: SessionModelSelection | None = None,
) -> SessionModelSelection:
    """Combine live ``events.jsonl`` observation with persisted record selection.

    - When a bounded scan skipped history without finding a newer tail model
      event (``uncertain=True``), refuse to emit a possibly stale override.
    - When ``events.jsonl`` observed an authoritative model, keep its observed
      effort and Fusion tier (even if cleared to ``None`` by a switch away and
      back); only backfill ``context_tier`` from *persisted*.
    - When ``events.jsonl`` has no model event (e.g. seeded before first turn),
      fall back to *persisted*.
    """
    observation = (
        read_session_model_observation(resume_session)
        if resume_session else SessionModelObservation()
    )
    if observation.uncertain:
        return SessionModelSelection()
    return combine_observed_and_persisted(observation.selection, persisted)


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

