"""Reconcile user-global ``~/.copilot/settings.json`` to Manager-owned ``main-marketplace``."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO
import uuid

from plugin_activation.state import (
    PluginStateError,
    open_binary_shared,
    replace_file_shared,
    settings_mutation_lock as _shared_settings_mutation_lock,
)
from plugin_resolve import PROMOTED_MARKETPLACE_NAME, PromotedMarketplaceOverride
from plugin_resolve.promoted_override import (
    INSTALL_FOOTPRINT_FILE,
    LOCAL_MANIFEST_NAME,
    LOCAL_MANIFEST_SCHEMA,
    LOCAL_MANIFEST_VERSION,
    MAIN_MARKETPLACE_DIR_NAME,
)

from . import checkout_durability
from . import knowledge_overlay as overlay
from ._promoted_overlay_cli import (
    is_standing_legacy_footprint as is_standing_legacy_footprint,
    is_standing_main_marketplace_source as is_standing_main_marketplace_source,
    resolve_user_copilot_home as resolve_user_copilot_home,
)
from ._promoted_overlay_discovery import is_default_upstream_marketplace_entry
from . import _promoted_user_settings_guards as _guards
from .promoted_footprint_ledger import PromotedFootprintOverlayError

_has_case_equivalent_container_key = _guards.has_case_equivalent_container_key
_has_case_equivalent_marketplace_key = _guards.has_case_equivalent_marketplace_key
_has_interrupted_promotion = _guards.has_interrupted_promotion
_hold_main_marketplace_read_lease = _guards.hold_main_marketplace_read_lease
_incompatible_installed_plugins = _guards.incompatible_installed_plugins
_incompatible_mirror_plugins = _guards.incompatible_mirror_plugins
_installed_plugins_cache_revision = _guards.installed_plugins_cache_revision
_installed_plugins_dir_fingerprint = _guards.installed_plugins_dir_fingerprint
_mirror_repo_matches_upstream = _guards.mirror_repo_matches_upstream
_missing_prior_directory = _guards.missing_prior_directory
_require_plain_ancestors_and_leaf = _guards.require_plain_ancestors_and_leaf


class _ConcurrentSettingsReplacement(PromotedFootprintOverlayError):
    """Internal signal that ``settings.json`` was atomically replaced during a lock-free read."""

USER_LEDGER_FILE_NAME = "promoted-user-marketplace.json"
USER_LEDGER_SCHEMA = "copilot-extensions.promoted-user-marketplace"
USER_LEDGER_VERSION = 1
MAX_SETTINGS_BYTES = 2 * 1024 * 1024
MAX_LEDGER_BYTES = 65536

_LEDGER_THREAD_LOCK = threading.Lock()
_ABS_WIN_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_BANNER_PREFIX_RE = re.compile(
    r"^(?:[ \t]*(?://[^\r\n]*)?(?:\r\n|\r|\n))+(?:[ \t]*//[^\r\n]*$)?|^[ \t]*//[^\r\n]*$"
)


def _split_leading_banner(text: str) -> tuple[str, str]:
    match = _BANNER_PREFIX_RE.match(text)
    if match is None:
        return "", text
    return text[: match.end()], text[match.end() :]

if sys.platform == "win32":
    import msvcrt

    def _lock_byte(stream: BinaryIO) -> None:
        if stream.seek(0, os.SEEK_END) == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_byte(stream: BinaryIO) -> None:
        stream.seek(0)
        msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _lock_byte(stream: BinaryIO) -> None:
        fcntl.lockf(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)

    def _unlock_byte(stream: BinaryIO) -> None:
        fcntl.lockf(stream.fileno(), fcntl.LOCK_UN, 1, 0)


def _is_fully_qualified(raw: str) -> bool: return bool(_ABS_WIN_RE.match(raw)) if os.name == "nt" else raw.startswith("/")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out: raise PromotedFootprintOverlayError(f"Duplicate JSON key: {k!r}")
        out[k] = v
    return out


def _read_settings_bounded(path: Path) -> tuple[str, dict[str, Any], bool]:
    _require_plain_ancestors_and_leaf(path, allow_missing=True)
    if not os.path.lexists(path): return "", {}, False
    try: st = path.lstat()
    except FileNotFoundError as exc: raise _ConcurrentSettingsReplacement(f"Settings disappeared: {path}") from exc
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SETTINGS_BYTES: raise PromotedFootprintOverlayError(f"Invalid or oversized settings: {path}")
    try:
        with open_binary_shared(path, nonblocking=True) as stream:
            fst = os.fstat(stream.fileno())
            if not stat.S_ISREG(fst.st_mode): raise PromotedFootprintOverlayError(f"Not a regular file: {path}")
            if (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino): raise _ConcurrentSettingsReplacement(f"Settings identity changed: {path}")
            raw_bytes = stream.read(MAX_SETTINGS_BYTES + 1)
    except FileNotFoundError as exc: raise _ConcurrentSettingsReplacement(f"Settings disappeared: {path}") from exc
    if len(raw_bytes) > MAX_SETTINGS_BYTES: raise PromotedFootprintOverlayError(f"Settings exceeds {MAX_SETTINGS_BYTES} bytes: {path}")
    try: text = raw_bytes.decode("utf-8-sig")
    except UnicodeError as exc: raise PromotedFootprintOverlayError(f"Invalid UTF-8 in {path}: {exc}") from exc
    prefix, body = _split_leading_banner(text)
    if not body.strip(): return prefix, {}, True
    try: parsed = json.loads(body, object_pairs_hook=_unique_object_pairs)
    except (ValueError, RecursionError) as exc: raise PromotedFootprintOverlayError(f"Malformed JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict): raise PromotedFootprintOverlayError(f"Expected JSON object in {path}")
    return prefix, parsed, True


def _render_settings(path: Path, prefix: str, data: dict[str, Any]) -> bytes:
    try: serialized = json.dumps(data, indent=2, allow_nan=False)
    except ValueError as exc: raise PromotedFootprintOverlayError(f"Non-finite JSON for {path}: {exc}") from exc
    if prefix and not prefix.endswith(("\n", "\r")): prefix = prefix + "\n"
    rendered = (prefix + serialized + "\n").encode("utf-8")
    if len(rendered) > MAX_SETTINGS_BYTES:
        raise PromotedFootprintOverlayError(
            f"Rendered settings exceed {MAX_SETTINGS_BYTES} byte limit: {path}"
        )
    return rendered


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    _require_plain_ancestors_and_leaf(path.parent, allow_missing=False)
    _require_plain_ancestors_and_leaf(path, allow_missing=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _require_plain_ancestors_and_leaf(path.parent, allow_missing=False)
        _require_plain_ancestors_and_leaf(path, allow_missing=True)
        replace_file_shared(tmp_path, path)
    finally:
        if os.path.lexists(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _write_settings_atomic(path: Path, prefix: str, data: dict[str, Any]) -> None:
    _atomic_write_bytes(path, _render_settings(path, prefix, data))


_write_settings_bytes_atomic = _atomic_write_bytes


@contextmanager
def _file_mutation_lock(target_path: Path, thread_lock: threading.Lock, *, timeout: float = 5.0) -> Iterator[None]:
    lp = target_path.with_name(f"{target_path.name}.lock")
    _require_plain_ancestors_and_leaf(target_path.parent, allow_missing=False)
    _require_plain_ancestors_and_leaf(lp, allow_missing=True)
    dl = time.monotonic() + timeout
    if not thread_lock.acquire(timeout=timeout): raise PromotedFootprintOverlayError(f"Timed out waiting for lock: {lp}")
    stream: BinaryIO | None = None
    locked = False
    try:
        if os.path.lexists(lp) and not stat.S_ISREG(lp.lstat().st_mode): raise PromotedFootprintOverlayError(f"Lock target is not a regular file: {lp}")
        stream = lp.open("a+b")
        while True:
            try: _lock_byte(stream); locked = True; break
            except OSError as exc:
                if time.monotonic() >= dl: raise PromotedFootprintOverlayError(f"Timed out waiting for lock: {lp}") from exc
                time.sleep(0.02)
        yield
    finally:
        if locked and stream is not None:
            try: _unlock_byte(stream)
            except OSError: pass
        if stream is not None:
            try: stream.close()
            except OSError: pass
        thread_lock.release()


@contextmanager
def _settings_mutation_lock(settings_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    try:
        with _shared_settings_mutation_lock(settings_path, timeout=timeout): yield
    except PluginStateError as exc: raise PromotedFootprintOverlayError(str(exc)) from exc


def _user_ledger_path(suite_root: Path) -> Path: return suite_root / "agent-worktrees" / USER_LEDGER_FILE_NAME
def _normalize_settings_key(settings_path: Path) -> str: return os.path.normcase(os.path.normpath(os.path.abspath(str(settings_path))))


def _read_regular_json_bounded(path: Path, *, max_bytes: int, label: str) -> dict[str, Any]:
    _require_plain_ancestors_and_leaf(path, allow_missing=False)
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode): raise PromotedFootprintOverlayError(f"{label} is not a regular file: {path}")
        if st.st_size > max_bytes: raise PromotedFootprintOverlayError(f"{label} exceeds size limit: {path}")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags), "rb") as s:
            fst = os.fstat(s.fileno())
            if not stat.S_ISREG(fst.st_mode) or (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino): raise PromotedFootprintOverlayError(f"{label} identity changed during read: {path}")
            raw = s.read(max_bytes + 1)
    except PromotedFootprintOverlayError: raise
    except OSError as exc: raise PromotedFootprintOverlayError(f"Failed to read {label} {path}: {exc}") from exc
    if len(raw) > max_bytes: raise PromotedFootprintOverlayError(f"{label} exceeds size limit: {path}")
    try: data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object_pairs)
    except (UnicodeError, ValueError, RecursionError) as exc: raise PromotedFootprintOverlayError(f"Malformed {label} JSON in {path}: {exc}") from exc
    if not isinstance(data, dict): raise PromotedFootprintOverlayError(f"Invalid {label}: expected JSON object in {path}")
    return data


def _validate_ledger_entry(
    entry: dict[str, Any], *, path: Path, expected_key: str | None = None, _allow_restore: bool = True,
) -> tuple[str, dict[str, Any]]:
    raw_sp = entry.get("settings_path")
    if not isinstance(raw_sp, str) or not raw_sp.strip():
        raise PromotedFootprintOverlayError(f"Missing settings_path in user ledger: {path}")
    norm_key = _normalize_settings_key(Path(raw_sp))
    if expected_key is not None and norm_key != expected_key:
        raise PromotedFootprintOverlayError(f"Mismatched user ledger key for {raw_sp!r} in {path}")
    had_prior = entry.get("had_prior")
    if type(had_prior) is not bool or "prior_value" not in entry:
        raise PromotedFootprintOverlayError(f"Invalid had_prior/prior_value in {path}")
    pv = entry["prior_value"]
    if bool(had_prior) != (pv is not None) or entry.get("stamped_value") is None:
        raise PromotedFootprintOverlayError(f"Inconsistent ledger entry in {path}")
    pending, existed, had_mps, pdel = entry.get("pending", False), entry.get("existed_before", True), entry.get("had_mps_key_before", True), entry.get("pending_delete", False)
    if type(pending) is not bool or type(existed) is not bool or type(had_mps) is not bool or type(pdel) is not bool or (pending and entry.get("pending_stamped_value") is None):
        raise PromotedFootprintOverlayError(f"Invalid pending/existed_before/had_mps_key_before in {path}")
    us, ur, pdid, wid = entry.get("upstream_source"), entry.get("upstream_repo"), entry.get("profile_dir_id"), entry.get("write_id")
    if (us is not None and not isinstance(us, dict)) or (ur is not None and (not isinstance(ur, str) or not ur.strip())) or (pdid is not None and not _guards.is_valid_profile_dir_id(pdid)) or (wid is not None and (not isinstance(wid, str) or not wid.strip())):
        raise PromotedFootprintOverlayError(f"Invalid upstream_source/upstream_repo/profile_dir_id/write_id in {path}")
    rest_raw, rest = entry.get("restore_entry"), None
    if rest_raw is not None:
        if not pdel or not _allow_restore or not isinstance(rest_raw, dict):
            raise PromotedFootprintOverlayError(f"Invalid restore_entry in {path}")
        rest = _validate_ledger_entry(rest_raw, path=path, expected_key=norm_key, _allow_restore=False)[1]
    return norm_key, _ledger_rec(Path(raw_sp), had_prior, pv, entry["stamped_value"], pending=pending, pending_stamped=entry.get("pending_stamped_value"), existed_before=existed, had_mps_key_before=had_mps, pending_delete=pdel, upstream_source=us, upstream_repo=ur, profile_dir_id=pdid, restore_entry=rest, write_id=wid)


def _read_user_ledger_entries_unlocked(suite_root: Path) -> dict[str, dict[str, Any]]:
    path = _user_ledger_path(suite_root)
    if not os.path.lexists(path):
        return {}
    data = _read_regular_json_bounded(path, max_bytes=MAX_LEDGER_BYTES, label="user marketplace ledger")
    if data.get("schema") != USER_LEDGER_SCHEMA or type(data.get("version")) is not int or data["version"] != USER_LEDGER_VERSION:
        raise PromotedFootprintOverlayError(f"Invalid user marketplace ledger schema or version: {path}")
    raw_entries = data.get("entries")
    if raw_entries is not None:
        if not isinstance(raw_entries, dict):
            raise PromotedFootprintOverlayError(f"Invalid user marketplace ledger entries: {path}")
        normalized: dict[str, dict[str, Any]] = {}
        for key, entry in raw_entries.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise PromotedFootprintOverlayError(f"Invalid user marketplace ledger entry: {path}")
            norm_key, validated = _validate_ledger_entry(entry, path=path, expected_key=key)
            normalized[norm_key] = validated
        return normalized
    norm_key, validated = _validate_ledger_entry(data, path=path)
    return {norm_key: validated}


def _write_user_ledger_entries_unlocked(suite_root: Path, entries: dict[str, dict[str, Any]]) -> None:
    path = _user_ledger_path(suite_root)
    if not entries:
        if os.path.lexists(path):
            _require_plain_ancestors_and_leaf(path, allow_missing=False)
            path.unlink()
            checkout_durability.directory(path.parent)
        return
    created_parent = not path.parent.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    if created_parent:
        checkout_durability.directory(path.parent.parent)
    record: dict[str, Any] = {"schema": USER_LEDGER_SCHEMA, "version": USER_LEDGER_VERSION, "entries": entries}
    try:
        payload = (json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    except ValueError as exc:
        raise PromotedFootprintOverlayError(f"Non-finite JSON in user ledger {path}: {exc}") from exc
    if len(payload) > MAX_LEDGER_BYTES:
        raise PromotedFootprintOverlayError(f"User marketplace ledger exceeds size limit: {path}")
    _atomic_write_bytes(path, payload)


def _read_user_ledger_entry_snapshot(suite_root: Path, settings_path: Path) -> tuple[bool, dict[str, Any] | None]:
    if not os.path.lexists(_user_ledger_path(suite_root)):
        return True, None
    key = _normalize_settings_key(settings_path)
    try:
        return True, _read_user_ledger_entries_unlocked(suite_root).get(key)
    except PromotedFootprintOverlayError as exc:
        if "identity changed" in str(exc) or "Failed to read" in str(exc):
            return False, None
        raise


def _read_user_ledger_entry(suite_root: Path, settings_path: Path, *, lock_timeout: float = 5.0) -> dict[str, Any] | None:
    ledger_path = _user_ledger_path(suite_root)
    if not os.path.lexists(ledger_path):
        return None
    key = _normalize_settings_key(settings_path)
    with _file_mutation_lock(ledger_path, _LEDGER_THREAD_LOCK, timeout=lock_timeout):
        return _read_user_ledger_entries_unlocked(suite_root).get(key)


def _update_user_ledger_entry(
    suite_root: Path, settings_path: Path, entry: dict[str, Any] | None, *, lock_timeout: float = 5.0,
) -> None:
    ledger_path = _user_ledger_path(suite_root)
    if entry is None and not os.path.lexists(ledger_path):
        return
    if entry is not None:
        created_parent = not ledger_path.parent.exists()
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        if created_parent:
            checkout_durability.directory(ledger_path.parent.parent)
    key = _normalize_settings_key(settings_path)
    with _file_mutation_lock(ledger_path, _LEDGER_THREAD_LOCK, timeout=lock_timeout):
        entries = _read_user_ledger_entries_unlocked(suite_root)
        if entry is None:
            entries.pop(key, None)
        else:
            if _normalize_settings_key(Path(str(entry["settings_path"]))) != key:
                raise PromotedFootprintOverlayError(f"User marketplace ledger entry path mismatch for {settings_path}")
            entries[key] = entry
        _write_user_ledger_entries_unlocked(suite_root, entries)


_MAX_SELECTOR_BYTES = 32


def _is_verified_main_marketplace(override: PromotedMarketplaceOverride, suite_root: Path) -> Path | None:
    selector = suite_root / INSTALL_FOOTPRINT_FILE
    try:
        _require_plain_ancestors_and_leaf(selector, allow_missing=False)
        st = selector.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_SELECTOR_BYTES:
            return None
        with open_binary_shared(selector, nonblocking=True) as stream:
            fst = os.fstat(stream.fileno())
            if not stat.S_ISREG(fst.st_mode) or (st.st_dev, st.st_ino) != (fst.st_dev, fst.st_ino):
                return None
            raw = stream.read(_MAX_SELECTOR_BYTES + 1)
        if len(raw) > _MAX_SELECTOR_BYTES or raw.decode("utf-8-sig").strip().lower() != "new":
            return None
        expected = suite_root / MAIN_MARKETPLACE_DIR_NAME
        _require_plain_ancestors_and_leaf(expected, allow_missing=False)
        if not expected.is_dir():
            return None
        resolved_expected = expected.resolve()
        if _has_interrupted_promotion(resolved_expected):
            return None
        if override.marketplace_dir.resolve() != resolved_expected:
            return None
        return resolved_expected
    except (PromotedFootprintOverlayError, PluginStateError, OSError, UnicodeError):
        return None


def _matches_main_marketplace_directory(current: Any, main_market: Path) -> bool:
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict) or set(source) != {"source", "path"} or source.get("source") != "directory":
        return False
    raw_path = source.get("path")
    if not isinstance(raw_path, str) or not _is_fully_qualified(raw_path) or ".." in Path(raw_path).parts:
        return False
    candidate = Path(raw_path)
    try:
        _require_plain_ancestors_and_leaf(candidate, allow_missing=False)
        return candidate.is_dir() and candidate.resolve() == main_market
    except (PromotedFootprintOverlayError, OSError):
        return False


def _declared_manifest_marketplace_paths(manifest_root: Path) -> list[Path]:
    manifest = manifest_root / LOCAL_MANIFEST_NAME
    if not os.path.lexists(manifest):
        return []
    try:
        data = _read_regular_json_bounded(manifest, max_bytes=MAX_LEDGER_BYTES, label="promoted-footprint manifest")
    except PromotedFootprintOverlayError:
        return []
    source_commit = data.get("source_commit")
    source_tree = data.get("source_tree")
    if (
        data.get("schema") != LOCAL_MANIFEST_SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != LOCAL_MANIFEST_VERSION
        or data.get("kind") != "local-promotion"
        or not isinstance(source_commit, str)
        or _SHA40_RE.fullmatch(source_commit) is None
        or not isinstance(source_tree, str)
        or _SHA40_RE.fullmatch(source_tree) is None
    ):
        return []
    try:
        _require_plain_ancestors_and_leaf(manifest_root, allow_missing=False)
    except PromotedFootprintOverlayError:
        return []
    root_abs = Path(os.path.abspath(str(manifest_root)))
    paths: list[Path] = []
    for field in ("marketplace_dir", "persistent_marketplace_dir"):
        rel = data.get(field)
        if not isinstance(rel, str) or not rel.strip():
            continue
        rel_text = rel.strip()
        rel_path = Path(rel_text)
        if _is_fully_qualified(rel_text) or rel_path.is_absolute() or ".." in rel_path.parts or rel_path.drive:
            continue
        target = Path(os.path.abspath(str(root_abs / rel_path)))
        if not target.is_relative_to(root_abs):
            continue
        try:
            _require_plain_ancestors_and_leaf(target, allow_missing=True)
        except PromotedFootprintOverlayError:
            continue
        paths.append(target)
    return paths


def _is_verified_managed_marketplace_path(raw_path: str, suite_root: Path) -> bool:
    """True only when ``raw_path`` matches an exact plain Manager-declared marketplace path."""
    candidate_path = Path(raw_path)
    try:
        _require_plain_ancestors_and_leaf(candidate_path, allow_missing=True)
    except PromotedFootprintOverlayError:
        return False
    candidate_norm = _normalize_settings_key(candidate_path)
    suite_abs = Path(os.path.abspath(str(suite_root)))
    if candidate_norm == _normalize_settings_key(suite_abs / MAIN_MARKETPLACE_DIR_NAME):
        return True
    for manifest_root in (suite_abs, suite_abs / "promoted-footprint"):
        for declared in _declared_manifest_marketplace_paths(manifest_root):
            if candidate_norm == _normalize_settings_key(declared):
                return True
    return False


def _has_incompatible_user_local_declaration(copilot_home: Path, main_market: Path) -> bool:
    """True when ``settings.local.json`` already declares ``copilot-extensions`` (or is unreadable)."""
    _ = main_market
    local_path = copilot_home / "settings.local.json"
    if not os.path.lexists(local_path):
        return False
    try:
        _prefix, existing, existed = _read_settings_bounded(local_path)
    except PromotedFootprintOverlayError:
        return True
    if not existed:
        return False
    if _has_case_equivalent_container_key(existing):
        return True
    raw_mps = existing.get("extraKnownMarketplaces")
    if raw_mps is None:
        return False
    if not isinstance(raw_mps, dict) or _has_case_equivalent_marketplace_key(raw_mps):
        return True
    return PROMOTED_MARKETPLACE_NAME in raw_mps


def _mismatched_repo_result(settings_path: Path, main_market: Path) -> dict[str, Any]:
    out = _res("skipped_mismatched_mirror_repo", settings_path, market=main_market)
    out["remediation"] = (
        "Manager's main-marketplace mirror lacks verified repository provenance or differs from this "
        "profile's upstream. Sync main-marketplace from this profile's upstream (e.g. 'worktree-manager update') "
        "and retry 'agent-worktrees refresh-promoted-overlays --include-user-settings'."
    )
    return out


def _incompatible_plugins_result(
    settings_path: Path, main_market: Path, incompatible: list[str], *, source: str = "cache",
) -> dict[str, Any]:
    names = ", ".join(incompatible)
    res = _res("skipped_incompatible_installed_plugins", settings_path, market=main_market)
    res["incompatible_plugins"], res["incompatible_source"] = incompatible, source
    res["remediation"] = (
        f"Refresh Manager's main-marketplace mirror from a compatible promoted release (for example via "
        f"'worktree-manager update') because mirror plugin(s) ({names}) lack standing main-marketplace "
        "support, then re-run 'agent-worktrees refresh-promoted-overlays --include-user-settings'."
        if source == "mirror"
        else f"Refresh cached plugin payload(s) ({names}) via 'copilot plugin update <plugin>@copilot-extensions', "
        "then re-run 'agent-worktrees refresh-promoted-overlays --include-user-settings --json'."
    )
    return res


def _is_healable_user_marketplace_entry(
    current: Any, override: PromotedMarketplaceOverride, *, suite_root: Path,
) -> bool:
    _ = override
    if is_default_upstream_marketplace_entry(current):
        return True
    if not isinstance(current, dict) or set(current) != {"source"}:
        return False
    source = current.get("source")
    if not isinstance(source, dict) or set(source) != {"source", "path"} or source.get("source") != "directory":
        return False
    raw_path = source.get("path")
    return isinstance(raw_path, str) and _is_fully_qualified(raw_path) and ".." not in Path(raw_path).parts and _is_verified_managed_marketplace_path(raw_path, suite_root)


def _entry_matches_live_stamp(current: Any, entry: dict[str, Any]) -> bool:
    if current is None:
        return False
    if overlay.same_json_value(current, entry.get("stamped_value")):
        return True
    if bool(entry.get("pending")) and "pending_stamped_value" in entry:
        return overlay.same_json_value(current, entry.get("pending_stamped_value"))
    return False


def _enter_rollback_maintenance(suite_root: Path) -> tuple[Any, str] | None:
    """Acquire the shared user-scope migration maintenance barrier when ``suite_root`` is a profile root."""
    if suite_root.name != ".copilot-extensions":
        return None
    from . import _installation_context

    ic: Any = _installation_context
    result = ic.enter_maintenance(
        scope="user",
        owner=f"agent-worktrees user-marketplace-rollback:{os.getpid()}",
        reason="restore pending user-global marketplace settings",
        expected_duration_seconds=60,
        os_profile=suite_root.parent,
    )
    return ic, str(result["token"])


_DEFAULT_UPSTREAM_SOURCE: dict[str, str] = {
    "source": "github",
    "repo": "ThomasMichon/copilot-extensions",
}


def _verified_upstream_source(
    had_prior: bool, prior_value: Any, *, suite_root: Path, existing_upstream: Any = None,
) -> dict[str, Any] | None:
    def _ok(src: Any) -> dict[str, Any] | None:
        if not isinstance(src, dict):
            return None
        k = str(src.get("source", "")).strip().lower()
        if k in {"directory", "local"}:
            p = src.get("path")
            return dict(src) if isinstance(p, str) and p and _is_verified_managed_marketplace_path(p, suite_root) else None
        return dict(src) if k else None

    if (hit := _ok(existing_upstream)) is not None:
        return hit
    if not had_prior:
        return dict(_DEFAULT_UPSTREAM_SOURCE)
    return _ok(prior_value.get("source")) if isinstance(prior_value, dict) else None


def _ledger_rec(
    sp: Path, had_prior: bool, prior_value: Any, stamped_value: Any,
    *, pending: bool = False, pending_stamped: Any = None, existed_before: bool = True,
    had_mps_key_before: bool = True, pending_delete: bool = False,
    upstream_source: dict[str, Any] | None = None, upstream_repo: str | None = None,
    profile_dir_id: list[int] | None = None, restore_entry: dict[str, Any] | None = None,
    write_id: str | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "settings_path": str(sp), "had_prior": had_prior, "prior_value": prior_value,
        "stamped_value": stamped_value, "pending": pending, "existed_before": existed_before,
        "had_mps_key_before": had_mps_key_before,
    }
    if pending_delete: rec["pending_delete"] = True
    if pending: rec["pending_stamped_value"] = pending_stamped
    if upstream_source is not None: rec["upstream_source"] = upstream_source
    if upstream_repo is not None: rec["upstream_repo"] = upstream_repo
    if profile_dir_id is not None: rec["profile_dir_id"] = list(profile_dir_id)
    if restore_entry is not None: rec["restore_entry"] = restore_entry
    if write_id is not None: rec["write_id"] = write_id
    return rec


def _can_retire_pending_delete(entry: Mapping[str, Any]) -> bool:
    return bool(entry.get("pending_delete")) and not bool(entry.get("had_prior")) and not bool(entry.get("existed_before", True))


def _settle_pending_delete_entry(
    suite_root: Path, settings_path: Path, entry: Mapping[str, Any], *, lock_timeout: float,
) -> str:
    checkout_durability.directory(settings_path.parent)
    restore = entry.get("restore_entry")
    if isinstance(restore, dict):
        if _guards.can_settle_pending_uncreated(restore, settings_path.parent):
            _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
            return "unchanged"
        _update_user_ledger_entry(suite_root, settings_path, restore, lock_timeout=lock_timeout)
        return "pending_unavailable_settings"
    _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
    return "retired"


def _rollback_noop_action(existing: Mapping[str, Any], prior_entry: Mapping[str, Any], settings_path: Path) -> str | None:
    if _has_case_equivalent_container_key(existing): return "preserved_operator_edit"
    raw_mps = existing.get("extraKnownMarketplaces")
    if raw_mps is None: return "retired_absent"
    if not isinstance(raw_mps, dict):
        raise PromotedFootprintOverlayError(f"extraKnownMarketplaces must be a JSON object in {settings_path}")
    if _has_case_equivalent_marketplace_key(raw_mps): return "preserved_operator_edit"
    current = raw_mps.get(PROMOTED_MARKETPLACE_NAME)
    if _entry_matches_live_stamp(current, dict(prior_entry)): return None
    had_prior, prior_value = bool(prior_entry["had_prior"]), prior_entry["prior_value"]
    at_prior = bool(prior_entry.get("pending")) and ((not had_prior and current is None) or (had_prior and overlay.same_json_value(current, prior_value)))
    return "unchanged" if at_prior else "preserved_operator_edit"


def _missing_prior_res(settings_path: Path, missing_dir: str) -> dict[str, Any]:
    out = _res("pending_missing_prior_directory", settings_path)
    out["missing_prior_directory"] = missing_dir
    out["remediation"] = (
        f"Prior marketplace directory no longer exists ({missing_dir}). Restore that directory or update "
        f"extraKnownMarketplaces.copilot-extensions in {settings_path} to your desired source "
        "(for example github:ThomasMichon/copilot-extensions), then re-run rollback to clear the pending record."
    )
    return out


def _res(
    action: str, settings_path: Path, *, changed: bool = False, market: Path | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"action": action, "settings_path": str(settings_path), "changed": changed}
    if market is not None:
        out["marketplace_dir"] = str(market)
    return out


def sync_user_global_marketplace(
    override: PromotedMarketplaceOverride | None,
    *,
    suite_root: Path,
    copilot_home: Path,
    lock_timeout: float = 5.0,
    env: Mapping[str, str] | None = None,
    source_is_standing_main: bool | None = None,
    rollback_capable: bool = True,
) -> dict[str, Any]:
    """Reconcile or roll back ``<copilot_home>/settings.json`` for ``copilot-extensions``."""
    raw_home = Path(copilot_home)
    if ".." in raw_home.parts:
        raise PromotedFootprintOverlayError(f"Path must not contain parent traversal: {raw_home}")
    copilot_home = raw_home if raw_home.is_absolute() else Path(os.getcwd()) / raw_home
    settings_path = copilot_home / "settings.json"
    environ = os.environ if env is None else env
    if environ.get("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE") == "1":
        return _res("skipped_disabled", settings_path)
    main_market: Path | None = None
    if override is not None:
        standing_main = (
            source_is_standing_main
            if source_is_standing_main is not None
            else is_standing_main_marketplace_source(suite_root=suite_root, env=env)
        )
        if not standing_main:
            return _res("skipped_non_main_override", settings_path)
        main_market = _is_verified_main_marketplace(override, suite_root)
        if main_market is None:
            return _res("skipped_non_main_override", settings_path)
        if not rollback_capable:
            return _res("skipped_manager_lacks_rollback_support", settings_path, market=main_market)

    if not os.path.lexists(copilot_home):
        if override is None:
            if not is_standing_legacy_footprint(suite_root):
                return _res("skipped_standing_new_footprint", settings_path)
            snap_ok, snap_entry = _read_user_ledger_entry_snapshot(suite_root, settings_path)
            if snap_entry is not None or (not snap_ok and _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout) is not None):
                return _res("pending_unavailable_profile", settings_path)
        return _res("skipped_absent_copilot_home", settings_path)
    _require_plain_ancestors_and_leaf(copilot_home, allow_missing=False)
    if not copilot_home.is_dir():
        raise PromotedFootprintOverlayError(f"Copilot home is not a directory: {copilot_home}")

    if override is None:
        if not is_standing_legacy_footprint(suite_root):
            return _res("skipped_standing_new_footprint", settings_path)
        snap_ok, snap_entry = _read_user_ledger_entry_snapshot(suite_root, settings_path)
        if snap_ok and snap_entry is None:
            return _res("unchanged", settings_path)
        if snap_ok and snap_entry is not None and not os.path.lexists(settings_path) and not bool(snap_entry.get("pending_delete")) and not bool(snap_entry.get("pending")):
            return _res("pending_unavailable_settings", settings_path)
        maint_handle: tuple[Any, str] | None = None
        try:
            try:
                maint_handle = _enter_rollback_maintenance(suite_root)
            except Exception:  # noqa: BLE001 - active migration maintenance defers implicit rollback
                return _res("skipped_maintenance_active", settings_path)
            if not is_standing_legacy_footprint(suite_root):
                return _res("skipped_standing_new_footprint", settings_path)
            prior_entry = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)
            if prior_entry is None:
                return _res("unchanged", settings_path)
            try:
                _pre_p, pre_ex, pre_ok = _read_settings_bounded(settings_path)
            except _ConcurrentSettingsReplacement:
                pre_ex, pre_ok = None, True
            if not pre_ok and not bool(prior_entry.get("pending")):
                if _can_retire_pending_delete(prior_entry):
                    return _res(_settle_pending_delete_entry(suite_root, settings_path, prior_entry, lock_timeout=lock_timeout), settings_path)
                return _res("pending_unavailable_settings", settings_path)
            if pre_ok and pre_ex is not None and not bool(prior_entry.get("pending")):
                if (noop := _rollback_noop_action(pre_ex, prior_entry, settings_path)) is not None:
                    _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
                    return _res(noop, settings_path)
                if bool(prior_entry["had_prior"]) and (pre_md := _missing_prior_directory(True, prior_entry["prior_value"])) is not None:
                    return _missing_prior_res(settings_path, pre_md)
            with _settings_mutation_lock(settings_path, timeout=lock_timeout):
                if not is_standing_legacy_footprint(suite_root):
                    return _res("skipped_standing_new_footprint", settings_path)
                prior_entry = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)
                if prior_entry is None:
                    return _res("unchanged", settings_path)
                had_prior, prior_value = bool(prior_entry["had_prior"]), prior_entry["prior_value"]
                prefix, existing, existed = _read_settings_bounded(settings_path)
                if not existed:
                    if _can_retire_pending_delete(prior_entry):
                        return _res(_settle_pending_delete_entry(suite_root, settings_path, prior_entry, lock_timeout=lock_timeout), settings_path)
                    if _guards.can_settle_pending_uncreated(prior_entry, copilot_home):
                        _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
                        return _res("unchanged", settings_path)
                    return _res("pending_unavailable_settings", settings_path)
                if (noop := _rollback_noop_action(existing, prior_entry, settings_path)) is not None:
                    _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
                    return _res(noop, settings_path)
                updated = dict(existing)
                new_mps = dict(existing["extraKnownMarketplaces"])
                if had_prior:
                    if (missing_dir := _missing_prior_directory(had_prior, prior_value)) is not None:
                        return _missing_prior_res(settings_path, missing_dir)
                    new_mps[PROMOTED_MARKETPLACE_NAME] = prior_value
                    updated["extraKnownMarketplaces"] = new_mps
                else:
                    new_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
                    if new_mps or bool(prior_entry.get("had_mps_key_before", True)):
                        updated["extraKnownMarketplaces"] = new_mps
                    else:
                        updated.pop("extraKnownMarketplaces", None)
                if not had_prior and not bool(prior_entry.get("existed_before", True)) and not updated and not prefix:
                    _update_user_ledger_entry(suite_root, settings_path, {**prior_entry, "pending_delete": True}, lock_timeout=lock_timeout)
                    settings_path.unlink(missing_ok=True)
                    checkout_durability.directory(settings_path.parent)
                else:
                    _write_settings_bytes_atomic(settings_path, _render_settings(settings_path, prefix, updated))
                _update_user_ledger_entry(suite_root, settings_path, None, lock_timeout=lock_timeout)
                return _res("restored_prior" if had_prior else "retired", settings_path, changed=True)
        finally:
            if maint_handle is not None:
                ic_mod, maint_token = maint_handle
                try:
                    ic_mod.release_maintenance(scope="user", maintenance_token=maint_token, os_profile=suite_root.parent)
                except Exception:  # noqa: BLE001 - best-effort release
                    pass

    assert main_market is not None
    if _has_incompatible_user_local_declaration(copilot_home, main_market):
        return _res("preserved_operator_edit", settings_path, market=main_market)
    desired = override.marketplace_definition()
    try:
        _pre_prefix, pre_existing, _pre_existed = _read_settings_bounded(settings_path)
    except _ConcurrentSettingsReplacement:
        pre_existing = None
    pre_upstream_known = False
    pre_upstream: Mapping[str, Any] | None = None
    if pre_existing is not None:
        if _has_case_equivalent_container_key(pre_existing):
            return _res("preserved_operator_edit", settings_path, market=main_market)
        pre_raw_mps = pre_existing.get("extraKnownMarketplaces")
        if "extraKnownMarketplaces" in pre_existing and not isinstance(pre_raw_mps, dict):
            raise PromotedFootprintOverlayError(f"extraKnownMarketplaces must be a JSON object in {settings_path}")
        if isinstance(pre_raw_mps, dict) and _has_case_equivalent_marketplace_key(pre_raw_mps):
            return _res("preserved_operator_edit", settings_path, market=main_market)
        pre_key_present = isinstance(pre_raw_mps, dict) and PROMOTED_MARKETPLACE_NAME in pre_raw_mps
        pre_current = pre_raw_mps.get(PROMOTED_MARKETPLACE_NAME) if isinstance(pre_raw_mps, dict) else None
        pre_snap_ok, pre_entry = _read_user_ledger_entry_snapshot(suite_root, settings_path)
        if pre_snap_ok:
            if pre_current is not None and (
                overlay.same_json_value(pre_current, desired)
                or _matches_main_marketplace_directory(pre_current, main_market)
            ) and not (pre_entry is not None and bool(pre_entry.get("pending"))):
                return _res("unchanged", settings_path, market=main_market)
            pre_owned = pre_entry is not None and _entry_matches_live_stamp(pre_current, pre_entry)
            if pre_key_present and not pre_owned and not _is_healable_user_marketplace_entry(pre_current, override, suite_root=suite_root):
                return _res("preserved_operator_edit", settings_path, market=main_market)
            pre_had_prior = bool(pre_entry["had_prior"]) if pre_owned and pre_entry is not None else (pre_current is not None)
            pre_prior_value = pre_entry["prior_value"] if pre_owned and pre_entry is not None else pre_current
            pre_upstream = _verified_upstream_source(
                pre_had_prior, pre_prior_value, suite_root=suite_root,
                existing_upstream=pre_entry.get("upstream_source") if pre_owned and pre_entry is not None else None,
            )
            pre_upstream_known = True

    cache_rev = _installed_plugins_cache_revision(copilot_home)
    plugins_fp = _installed_plugins_dir_fingerprint(copilot_home)
    incompatible = _incompatible_installed_plugins(copilot_home)
    if incompatible:
        if not os.path.lexists(settings_path):
            snap_pd_ok, snap_pd = _read_user_ledger_entry_snapshot(suite_root, settings_path)
            if (snap_pd_ok and snap_pd is not None and _can_retire_pending_delete(snap_pd)) or not snap_pd_ok:
                with _settings_mutation_lock(settings_path, timeout=lock_timeout):
                    if not os.path.lexists(settings_path):
                        live_pd = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)
                        if live_pd is not None and _can_retire_pending_delete(live_pd):
                            _settle_pending_delete_entry(suite_root, settings_path, live_pd, lock_timeout=lock_timeout)
        return _incompatible_plugins_result(settings_path, main_market, incompatible)

    with _hold_main_marketplace_read_lease(main_market, timeout=lock_timeout):
        if (
            _has_interrupted_promotion(main_market)
            or _is_verified_main_marketplace(override, suite_root) is None
            or not is_standing_main_marketplace_source(suite_root=suite_root, env=env)
        ):
            return _res("skipped_non_main_override", settings_path)
        incompat_mirror = _incompatible_mirror_plugins(main_market)
        if incompat_mirror:
            return _incompatible_plugins_result(settings_path, main_market, incompat_mirror, source="mirror")
        if pre_upstream_known and not _mirror_repo_matches_upstream(suite_root, pre_upstream):
            return _mismatched_repo_result(settings_path, main_market)
        for _attempt in range(2):
            written_meta: dict[str, Any] | None = None
            with _settings_mutation_lock(settings_path, timeout=lock_timeout):
                if _installed_plugins_cache_revision(copilot_home) == cache_rev:
                    if _has_incompatible_user_local_declaration(copilot_home, main_market):
                        return _res("preserved_operator_edit", settings_path, market=main_market)
                    prefix, existing, existed = _read_settings_bounded(settings_path)
                    if _has_case_equivalent_container_key(existing):
                        return _res("preserved_operator_edit", settings_path, market=main_market)
                    raw_mps = existing.get("extraKnownMarketplaces")
                    if "extraKnownMarketplaces" in existing and not isinstance(raw_mps, dict):
                        raise PromotedFootprintOverlayError(f"extraKnownMarketplaces must be a JSON object in {settings_path}")
                    marketplaces = dict(raw_mps) if isinstance(raw_mps, dict) else {}
                    if _has_case_equivalent_marketplace_key(marketplaces):
                        return _res("preserved_operator_edit", settings_path, market=main_market)
                    key_present = PROMOTED_MARKETPLACE_NAME in marketplaces
                    current = marketplaces.get(PROMOTED_MARKETPLACE_NAME)
                    prior_entry = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)
                    if not existed and prior_entry is not None and _can_retire_pending_delete(prior_entry):
                        _settle_pending_delete_entry(suite_root, settings_path, prior_entry, lock_timeout=lock_timeout)
                        prior_entry = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)

                    if current is not None and (overlay.same_json_value(current, desired) or _matches_main_marketplace_directory(current, main_market)):
                        if prior_entry is not None and bool(prior_entry.get("pending")):
                            us_fin = _verified_upstream_source(bool(prior_entry["had_prior"]), prior_entry["prior_value"], suite_root=suite_root, existing_upstream=prior_entry.get("upstream_source"))
                            ur_fin = prior_entry.get("upstream_repo") or _guards.verified_upstream_repo(suite_root, us_fin)
                            rec = _ledger_rec(
                                settings_path, bool(prior_entry["had_prior"]), prior_entry["prior_value"], current,
                                existed_before=bool(prior_entry.get("existed_before", True)),
                                had_mps_key_before=bool(prior_entry.get("had_mps_key_before", True)),
                                upstream_source=us_fin, upstream_repo=ur_fin if isinstance(ur_fin, str) else None,
                            ) if _entry_matches_live_stamp(current, prior_entry) else None
                            _update_user_ledger_entry(suite_root, settings_path, rec, lock_timeout=lock_timeout)
                        return _res("unchanged", settings_path, market=main_market)

                    owned = prior_entry is not None and _entry_matches_live_stamp(current, prior_entry)
                    if key_present and not owned and not _is_healable_user_marketplace_entry(current, override, suite_root=suite_root):
                        return _res("preserved_operator_edit", settings_path, market=main_market)

                    had_prior = bool(prior_entry["had_prior"]) if owned and prior_entry is not None else (current is not None)
                    prior_value = prior_entry["prior_value"] if owned and prior_entry is not None else current
                    upstream_src = _verified_upstream_source(
                        had_prior, prior_value, suite_root=suite_root,
                        existing_upstream=prior_entry.get("upstream_source") if owned and prior_entry is not None else None,
                    )
                    if not _mirror_repo_matches_upstream(suite_root, upstream_src):
                        return _mismatched_repo_result(settings_path, main_market)
                    upstream_repo = _guards.verified_upstream_repo(suite_root, upstream_src)
                    updated = {**existing, "extraKnownMarketplaces": {**marketplaces, PROMOTED_MARKETPLACE_NAME: desired}}
                    rendered = _render_settings(settings_path, prefix, updated)
                    existed_before = bool(prior_entry.get("existed_before", True)) if owned and prior_entry is not None else existed
                    had_mps_before = bool(prior_entry.get("had_mps_key_before", True)) if owned and prior_entry is not None else ("extraKnownMarketplaces" in existing)
                    prev_stamp = prior_entry["stamped_value"] if owned and prior_entry is not None else desired
                    _update_user_ledger_entry(
                        suite_root, settings_path,
                        _ledger_rec(settings_path, had_prior, prior_value, prev_stamp, pending=True, pending_stamped=desired, existed_before=existed_before, had_mps_key_before=had_mps_before, upstream_source=upstream_src, upstream_repo=upstream_repo, profile_dir_id=_guards.profile_dir_id(copilot_home) if (not existed_before and not had_prior) else None),
                        lock_timeout=lock_timeout,
                    )
                    if (
                        _has_interrupted_promotion(main_market)
                        or _is_verified_main_marketplace(override, suite_root) is None
                        or not is_standing_main_marketplace_source(suite_root=suite_root, env=env)
                    ):
                        _update_user_ledger_entry(suite_root, settings_path, prior_entry, lock_timeout=lock_timeout)
                        return _res("skipped_non_main_override", settings_path)
                    _write_settings_bytes_atomic(settings_path, rendered)
                    final_entry = _ledger_rec(settings_path, had_prior, prior_value, desired, existed_before=existed_before, had_mps_key_before=had_mps_before, upstream_source=upstream_src, upstream_repo=upstream_repo, write_id=uuid.uuid4().hex)
                    _update_user_ledger_entry(suite_root, settings_path, final_entry, lock_timeout=lock_timeout)
                    written_meta = {
                        "action": "stamped" if current is None else "updated", "had_prior": had_prior, "prior_value": prior_value,
                        "had_mps_key_before": "extraKnownMarketplaces" in existing, "existed_before": existed_before,
                        "prior_entry": prior_entry, "written_entry": final_entry,
                    }
            if written_meta is not None:
                if _installed_plugins_dir_fingerprint(copilot_home) != plugins_fp:
                    post_incompat = _incompatible_installed_plugins(copilot_home)
                    if post_incompat:
                        _revert_incompatible_stamp(
                            suite_root, settings_path, desired=desired,
                            had_prior=bool(written_meta["had_prior"]), prior_value=written_meta["prior_value"],
                            had_mps_key_before=bool(written_meta["had_mps_key_before"]),
                            existed_before=bool(written_meta["existed_before"]),
                            prior_entry=written_meta["prior_entry"], written_entry=written_meta["written_entry"],
                            lock_timeout=lock_timeout,
                        )
                        return _incompatible_plugins_result(settings_path, main_market, post_incompat)
                return _res(str(written_meta["action"]), settings_path, changed=True, market=main_market)
            cache_rev = _installed_plugins_cache_revision(copilot_home)
            plugins_fp = _installed_plugins_dir_fingerprint(copilot_home)
            incompatible = _incompatible_installed_plugins(copilot_home)
            if incompatible:
                return _incompatible_plugins_result(settings_path, main_market, incompatible)
    return _incompatible_plugins_result(settings_path, main_market, _incompatible_installed_plugins(copilot_home) or ["<changed-concurrently>"])


def _revert_incompatible_stamp(
    suite_root: Path, settings_path: Path, *, desired: dict[str, Any], had_prior: bool, prior_value: Any,
    had_mps_key_before: bool, existed_before: bool, prior_entry: dict[str, Any] | None,
    lock_timeout: float, written_entry: dict[str, Any] | None = None,
) -> None:
    """Undo a stamp when an out-of-band in-place reader overwrite raced with the lock window."""
    with _settings_mutation_lock(settings_path, timeout=lock_timeout):
        live_entry = _read_user_ledger_entry(suite_root, settings_path, lock_timeout=lock_timeout)
        if written_entry is not None and (live_entry is None or not overlay.same_json_value(live_entry, written_entry)):
            return
        prefix, existing, existed = _read_settings_bounded(settings_path)
        if not existed:
            return
        raw_mps = existing.get("extraKnownMarketplaces")
        if not isinstance(raw_mps, dict) or not overlay.same_json_value(raw_mps.get(PROMOTED_MARKETPLACE_NAME), desired):
            return
        reverted = dict(existing)
        new_mps = dict(raw_mps)
        if had_prior:
            new_mps[PROMOTED_MARKETPLACE_NAME] = prior_value
            reverted["extraKnownMarketplaces"] = new_mps
        else:
            new_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
            if new_mps or had_mps_key_before:
                reverted["extraKnownMarketplaces"] = new_mps
            else:
                reverted.pop("extraKnownMarketplaces", None)
        if not existed_before and not reverted and not prefix:
            if live_entry is not None:
                pending_del = {**live_entry, "pending_delete": True}
                if prior_entry is not None:
                    pending_del["restore_entry"] = prior_entry
                _update_user_ledger_entry(suite_root, settings_path, pending_del, lock_timeout=lock_timeout)
            settings_path.unlink(missing_ok=True)
            checkout_durability.directory(settings_path.parent)
        else:
            _write_settings_bytes_atomic(settings_path, _render_settings(settings_path, prefix, reverted))
        _update_user_ledger_entry(suite_root, settings_path, prior_entry, lock_timeout=lock_timeout)
