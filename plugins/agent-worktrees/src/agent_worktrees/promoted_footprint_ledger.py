"""Zero-dependency reader for the promoted-footprint overlay ownership ledger.

Packaged alongside ``knowledge_overlay.py`` in ``worktree-manager``'s standalone
``knowledge_composition`` runtime assets so composition can check whether a
``copilot-extensions`` marketplace entry in ``settings.local.json`` is ledger-
owned without importing the full ``agent_worktrees`` runtime or ``plugin_resolve``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any

from plugin_resolve import PROMOTED_MARKETPLACE_NAME

LEDGER_FILE_NAME = "promoted-footprint-overlays.json"
LEDGER_SCHEMA = "copilot-extensions.promoted-footprint-overlays"
LEDGER_VERSION = 1

_READ_RETRY_ATTEMPTS = 5
_READ_RETRY_SLEEP_SECONDS = 0.02


class PromotedFootprintOverlayError(RuntimeError):
    """Raised when a promoted-footprint settings overlay cannot be safely managed."""


def default_suite_root() -> Path:
    """Return the default suite state root (strictly outside ``~/.copilot``)."""
    return Path.home() / ".copilot-extensions"


def _effective_default_suite_root() -> Path:
    if __package__:
        sibling = sys.modules.get(f"{__package__}.promoted_footprint_overlay")
        resolver = getattr(sibling, "default_suite_root", None)
        if callable(resolver):
            resolved = resolver()
            if isinstance(resolved, Path):
                return resolved
    return default_suite_root()


def ledger_path(suite_root: Path | None = None) -> Path:
    """Return the ownership ledger path under ``~/.copilot-extensions/agent-worktrees``."""
    base = _effective_default_suite_root() if suite_root is None else Path(suite_root)
    return base / "agent-worktrees" / LEDGER_FILE_NAME


def _normalize_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path.resolve())))


def _check_ordinary_file(path: Path) -> None:
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PromotedFootprintOverlayError(
                f"Refusing linked overlay ledger path: {candidate}"
            )


def _read_text_with_replace_retry(path: Path) -> str | None:
    for attempt in range(_READ_RETRY_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except PermissionError:
            if attempt + 1 >= _READ_RETRY_ATTEMPTS:
                raise
            time.sleep(_READ_RETRY_SLEEP_SECONDS)
    return None


def _load_ledger_unlocked(path: Path) -> dict[str, dict[str, Any]]:
    from . import knowledge_overlay as overlay

    _check_ordinary_file(path)
    if not path.is_file():
        return {}
    try:
        raw = _read_text_with_replace_retry(path)
        if raw is None:
            return {}
        parsed = json.loads(raw, object_pairs_hook=overlay.unique_json_object)
    except (OSError, ValueError) as exc:
        raise PromotedFootprintOverlayError(
            f"Cannot read promoted-footprint overlay ledger {path}: {exc}"
        ) from exc
    if (
        not isinstance(parsed, dict)
        or parsed.get("schema") != LEDGER_SCHEMA
        or parsed.get("version") != LEDGER_VERSION
        or not isinstance(parsed.get("entries"), dict)
    ):
        raise PromotedFootprintOverlayError(
            f"Unsupported promoted-footprint overlay ledger format: {path}"
        )
    entries: dict[str, dict[str, Any]] = {}
    for key, value in parsed["entries"].items():
        if isinstance(key, str) and isinstance(value, dict):
            entries[key] = dict(value)
    return entries


def is_ledger_owned_marketplace(
    settings_local_path: Path,
    marketplace: str,
    current_value: Any,
    *,
    suite_root: Path | None = None,
    lock_factory: Callable[[Path], AbstractContextManager[Any]] | None = None,
) -> bool:
    """True when ``settings_local_path``'s ``marketplace`` entry matches our ledger record."""
    if marketplace != PROMOTED_MARKETPLACE_NAME or current_value is None:
        return False
    from . import knowledge_overlay as overlay

    path = ledger_path(suite_root)
    try:
        if not path.is_file():
            return False
        lock_cm: AbstractContextManager[Any] = (
            lock_factory(path) if lock_factory is not None else nullcontext()
        )
        with lock_cm:
            entries = _load_ledger_unlocked(path)
    except (OSError, TimeoutError, PromotedFootprintOverlayError):
        return False
    record = entries.get(_normalize_key(settings_local_path))
    if not isinstance(record, dict) or record.get("marketplace") != marketplace:
        return False
    return overlay.same_json_value(current_value, record.get("value"))
