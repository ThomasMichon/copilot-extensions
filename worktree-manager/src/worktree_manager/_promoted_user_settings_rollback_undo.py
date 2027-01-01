"""Durable, retryable rollback undo journal for user-global marketplace restoration."""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from plugin_activation.state import replace_file_shared
from plugin_resolve import PROMOTED_MARKETPLACE_NAME

UNDO_LEDGER_FILE_NAME = "promoted-user-marketplace-rollback-undo.json"
UNDO_LEDGER_SCHEMA = "copilot-extensions.promoted-user-marketplace-rollback-undo"
UNDO_LEDGER_VERSION = 1
MAX_UNDO_LEDGER_BYTES = 256 * 1024

_UNDO_THREAD_LOCK = threading.Lock()


def rollback_undo_path(suite_root: Path) -> Path:
    return suite_root / "agent-worktrees" / UNDO_LEDGER_FILE_NAME


def _read_strict_footprint(home: Path) -> tuple[str | None, str | None]:
    """Return ``(footprint, error)`` using strict selector verification."""
    from .agent_plugin_runtime import read_install_footprint

    try:
        return read_install_footprint(home), None
    except (OSError, ValueError) as exc:
        return None, str(exc)


def _read_undo_entries_unlocked(suite_root: Path) -> dict[str, Any]:
    from . import _promoted_user_settings_rollback as rb

    path = rollback_undo_path(suite_root)
    if not os.path.lexists(path):
        return {}
    data = rb._read_regular_json_bounded(path, max_bytes=MAX_UNDO_LEDGER_BYTES, label="rollback undo journal")
    if (
        data.get("schema") != UNDO_LEDGER_SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != UNDO_LEDGER_VERSION
        or not isinstance(data.get("entries"), dict)
    ):
        raise rb.UserSettingsRollbackError(f"Invalid rollback undo journal: {path}")
    return dict(data["entries"])


def _validate_undo_record(key: str, rec: Any, *, path: Path) -> tuple[str, dict[str, Any]]:
    from . import _promoted_user_settings_rollback as rb

    if not isinstance(key, str) or not key:
        raise rb.UserSettingsRollbackError(f"Invalid rollback undo key in {path}")
    if not isinstance(rec, dict):
        raise rb.UserSettingsRollbackError(f"Rollback undo record for {key!r} must be an object in {path}")
    raw_sp = rec.get("settings_path")
    if not isinstance(raw_sp, str) or not raw_sp.strip() or not rb._is_valid_settings_target(raw_sp):
        raise rb.UserSettingsRollbackError(f"Invalid settings_path target in rollback undo journal: {raw_sp!r} ({path})")
    norm_key = rb._normalize_settings_key(Path(raw_sp))
    if norm_key != key:
        raise rb.UserSettingsRollbackError(f"Mismatched rollback undo key for {raw_sp!r} in {path}")
    if "key" in rec and rec["key"] != key:
        raise rb.UserSettingsRollbackError(f"Mismatched embedded key for {raw_sp!r} in {path}")
    raw_entry = rec.get("entry")
    if not isinstance(raw_entry, dict):
        raise rb.UserSettingsRollbackError(f"Missing ledger entry object in rollback undo record for {raw_sp!r}")
    _, valid_entry = rb._validate_ledger_entry(raw_entry, path=path, expected_key=norm_key)
    stamped_value = rec.get("stamped_value")
    if not isinstance(stamped_value, dict):
        raise rb.UserSettingsRollbackError(f"Invalid stamped_value in rollback undo record for {raw_sp!r}")
    written_had_prior = rec.get("written_had_prior")
    if type(written_had_prior) is not bool:
        raise rb.UserSettingsRollbackError(f"Invalid written_had_prior in rollback undo record for {raw_sp!r}")
    if "written_value" not in rec:
        raise rb.UserSettingsRollbackError(f"Missing written_value in rollback undo record for {raw_sp!r}")
    written_value = rec["written_value"]
    if written_had_prior and written_value is None:
        raise rb.UserSettingsRollbackError(f"written_had_prior=True requires non-null written_value for {raw_sp!r}")
    if not written_had_prior and written_value is not None:
        raise rb.UserSettingsRollbackError(f"written_had_prior=False requires null written_value for {raw_sp!r}")
    mig_id = rec.get("migration_id")
    if mig_id is not None and (not isinstance(mig_id, str) or not mig_id.strip()):
        raise rb.UserSettingsRollbackError(f"Invalid migration_id in rollback undo record for {raw_sp!r}")
    removed_file = rec.get("removed_file", False)
    if type(removed_file) is not bool:
        raise rb.UserSettingsRollbackError(f"Invalid removed_file in rollback undo record for {raw_sp!r}")
    validated: dict[str, Any] = {
        "key": norm_key,
        "settings_path": raw_sp,
        "entry": valid_entry,
        "stamped_value": stamped_value,
        "written_had_prior": written_had_prior,
        "written_value": written_value,
        "removed_file": removed_file,
    }
    if mig_id is not None:
        validated["migration_id"] = mig_id
    return norm_key, validated


def _write_undo_entries_unlocked(suite_root: Path, entries: dict[str, Any]) -> None:
    from . import _promoted_user_settings_rollback as rb

    path = rollback_undo_path(suite_root)
    if not entries:
        if os.path.lexists(path):
            rb._require_plain_ancestors_and_leaf(path, allow_missing=False)
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(
            {"schema": UNDO_LEDGER_SCHEMA, "version": UNDO_LEDGER_VERSION, "entries": entries},
            indent=2, sort_keys=True, allow_nan=False,
        ) + "\n"
    ).encode("utf-8")
    if len(raw) > MAX_UNDO_LEDGER_BYTES:
        raise rb.UserSettingsRollbackError(f"Rollback undo journal exceeds size limit: {path}")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file_shared(tmp_path, path)
        rb._fsync_directory(path.parent)
    finally:
        if os.path.lexists(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass


def persist_rollback_undo_record(
    suite_root: Path, key: str, record: dict[str, Any], *, lock_timeout: float = 5.0,
) -> None:
    """Persist one profile's undo metadata BEFORE mutating ``settings.json`` during rollback."""
    from . import _promoted_user_settings_rollback as rb

    path = rollback_undo_path(suite_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with rb._file_mutation_lock(path, _UNDO_THREAD_LOCK, timeout=lock_timeout):
        entries = _read_undo_entries_unlocked(suite_root) if os.path.lexists(path) else {}
        entries[key] = record
        _write_undo_entries_unlocked(suite_root, entries)


def remove_rollback_undo_record(
    suite_root: Path, key: str, *, lock_timeout: float = 5.0,
) -> None:
    from . import _promoted_user_settings_rollback as rb

    path = rollback_undo_path(suite_root)
    if not os.path.lexists(path):
        return
    with rb._file_mutation_lock(path, _UNDO_THREAD_LOCK, timeout=lock_timeout):
        entries = _read_undo_entries_unlocked(suite_root)
        entries.pop(key, None)
        _write_undo_entries_unlocked(suite_root, entries)


def clear_rollback_undo(
    home: Path, *, migration_id: str | None = None, lock_timeout: float = 5.0,
) -> None:
    """Remove rollback undo records once a legacy rollback has verified and settled."""
    from . import _promoted_user_settings_rollback as rb

    suite_root = home / ".copilot-extensions"
    path = rollback_undo_path(suite_root)
    if not os.path.lexists(path):
        return
    with rb._file_mutation_lock(path, _UNDO_THREAD_LOCK, timeout=lock_timeout):
        if migration_id is None:
            _write_undo_entries_unlocked(suite_root, {})
            return
        entries = _read_undo_entries_unlocked(suite_root)
        remaining = {
            k: v for k, v in entries.items()
            if not (isinstance(v, dict) and v.get("migration_id") == migration_id)
        }
        if len(remaining) != len(entries):
            _write_undo_entries_unlocked(suite_root, remaining)


def clear_verified_legacy_rollback_undo(
    home: Path, *, migration_id: str, lock_timeout: float = 5.0,
) -> None:
    """Clear only ``migration_id``'s undo records after verifying selector is ``legacy`` and journal is ``rolled-back``."""
    from . import _promoted_user_settings_rollback as rb

    fp, _err = _read_strict_footprint(home)
    if fp != "legacy":
        return
    completed, hist_err = _completed_rollback_migration_ids(home)
    if hist_err is not None or migration_id not in completed:
        return
    try:
        clear_rollback_undo(home, migration_id=migration_id, lock_timeout=lock_timeout)
    except (rb.UserSettingsRollbackError, OSError, RecursionError):
        pass


def _is_owned_restamp_ledger(
    live_ent: dict[str, Any] | None, rec: dict[str, Any], pending_ent: dict[str, Any],
) -> bool:
    from . import _promoted_user_settings_rollback as rb

    if live_ent is None:
        return False
    base = {k: v for k, v in live_ent.items() if k != "pending_delete"}
    return rb._same_json_value(base, rec["entry"]) or rb._same_json_value(base, pending_ent)


def _settle_absent_restamp_pending_delete(
    suite_root: Path, sp: Path, norm_key: str, rec: dict[str, Any],
    *, lock_timeout: float, already_locked: bool = False,
) -> None:
    from . import _promoted_user_settings_rollback as rb

    ledger = rb.user_ledger_path(suite_root)
    if not os.path.lexists(ledger):
        return
    pending_ent = {**rec["entry"], "pending": True, "pending_stamped_value": rec["stamped_value"]}
    with (contextlib.nullcontext() if already_locked else rb._settings_mutation_lock(sp, timeout=lock_timeout)):
        if os.path.lexists(sp) or not os.path.lexists(ledger):
            return
        with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=lock_timeout):
            entries = rb._read_ledger_entries_unlocked(suite_root)
            live_ent = entries.get(norm_key)
            if live_ent is not None and bool(live_ent.get("pending_delete")) and _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                rb._fsync_directory(sp.parent)
                entries.pop(norm_key, None)
                rb._write_ledger_entries_unlocked(suite_root, entries)


def _revert_restamp_for_incompatible_cache(
    suite_root: Path, sp: Path, norm_key: str, rec: dict[str, Any],
    *, had_mps_key_before: bool, lock_timeout: float, already_locked: bool = False,
) -> bool:
    """Undo a still-owned restamp; return ``False`` if a newer stamp owns the ledger."""
    from . import _promoted_user_settings_rollback as rb

    pending_ent = {**rec["entry"], "pending": True, "pending_stamped_value": rec["stamped_value"]}
    with (contextlib.nullcontext() if already_locked else rb._settings_mutation_lock(sp, timeout=lock_timeout)):
        ledger = rb.user_ledger_path(suite_root)
        if not os.path.lexists(ledger):
            return False
        with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=lock_timeout):
            live_ent = rb._read_ledger_entries_unlocked(suite_root).get(norm_key)
            if live_ent is None or not _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                return False
        prefix, existing, existed = rb._read_settings_bounded(sp)
        if not existed:
            _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=lock_timeout, already_locked=True)
            return True
        raw_mps = existing.get("extraKnownMarketplaces")
        if not isinstance(raw_mps, dict) or not rb._same_json_value(raw_mps.get(PROMOTED_MARKETPLACE_NAME), rec["stamped_value"]): return True
        reverted, new_mps = dict(existing), dict(raw_mps)
        if bool(rec["written_had_prior"]):
            new_mps[PROMOTED_MARKETPLACE_NAME] = rec["written_value"]
            reverted["extraKnownMarketplaces"] = new_mps
        else:
            new_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
            if new_mps or had_mps_key_before: reverted["extraKnownMarketplaces"] = new_mps
            else: reverted.pop("extraKnownMarketplaces", None)
        if not bool(rec["written_had_prior"]) and bool(rec.get("removed_file")) and not reverted and not prefix:
            if not os.path.lexists(ledger):
                return False
            with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=lock_timeout):
                entries = rb._read_ledger_entries_unlocked(suite_root)
                live_ent = entries.get(norm_key)
                if live_ent is None or not _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                    return False
                if not bool(live_ent.get("pending_delete")):
                    entries[norm_key] = {**live_ent, "pending_delete": True}
                    rb._write_ledger_entries_unlocked(suite_root, entries)
            sp.unlink(missing_ok=True); rb._fsync_directory(sp.parent)
        else:
            rb._write_settings_atomic(sp, prefix, reverted)
        if os.path.lexists(ledger):
            with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=lock_timeout):
                entries = rb._read_ledger_entries_unlocked(suite_root)
                if _is_owned_restamp_ledger(entries.get(norm_key), rec, pending_ent):
                    entries.pop(norm_key, None); rb._write_ledger_entries_unlocked(suite_root, entries)
        return True


def _completed_rollback_migration_ids(home: Path) -> tuple[set[str], str | None]:
    """Return ``(completed_ids, error)``; fails closed when migration journals are unreadable."""
    from . import footprint_migration_state as states

    try:
        journals = states.read_journals(home)
    except (OSError, ValueError) as exc:
        return set(), f"Cannot read footprint migration history: {exc}"
    return {
        str(j["migrationId"])
        for j in journals
        if isinstance(j, dict)
        and j.get("direction") == "new-to-legacy"
        and j.get("state") == "rolled-back"
        and isinstance(j.get("migrationId"), str)
        and j["migrationId"]
    }, None


def reapply_user_marketplace_after_failed_rollback(
    home: Path,
    undo_records: list[dict[str, Any]] | None = None,
    *,
    timeout: float = 5.0,
    migration_id: str | None = None,
) -> dict[str, Any]:
    """Re-stamp profiles and restore ledger entries when a failed rollback reverts to ``new``.

    When ``migration_id`` is supplied (automatic compensation), only undo records owned by
    that migration are replayed. When ``migration_id`` is omitted (explicit Manager retry),
    records owned by completed rollbacks are ignored.
    """
    from . import _promoted_user_settings_rollback as rb

    suite_root = home / ".copilot-extensions"
    fp, fp_err = _read_strict_footprint(home)
    if fp == "legacy":
        return {"status": "skipped_standing_legacy_footprint", "results": [], "errors": []}
    if fp != "new":
        return {
            "status": "partial",
            "results": [],
            "errors": [{
                "settings_path": str(suite_root / "install-footprint"),
                "error": fp_err or "install-footprint selector could not be verified as 'new'",
            }],
        }
    dl = time.monotonic() + max(0.0, timeout)
    undo_file = rollback_undo_path(suite_root)
    persisted: dict[str, Any] = {}
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    if os.path.lexists(undo_file):
        rem0 = rb._remaining_timeout(dl, timeout)
        if rem0 <= 0:
            results.append({"action": "pending_lock_budget_exhausted", "settings_path": str(undo_file), "changed": False})
        else:
            try:
                with rb._file_mutation_lock(undo_file, _UNDO_THREAD_LOCK, timeout=rem0):
                    persisted = _read_undo_entries_unlocked(suite_root)
            except (rb.UserSettingsRollbackError, OSError, RecursionError) as exc:
                if "Timed out waiting for" in str(exc):
                    results.append({"action": "pending_lock_budget_exhausted", "settings_path": str(undo_file), "changed": False})
                else:
                    errors.append({"settings_path": str(undo_file), "error": str(exc)})
    if undo_records:
        for raw_rec in undo_records:
            if isinstance(raw_rec, dict) and isinstance(raw_rec.get("key"), str):
                persisted.setdefault(raw_rec["key"], raw_rec)
            else:
                bad_sp = str(raw_rec.get("settings_path")) if isinstance(raw_rec, dict) and raw_rec.get("settings_path") else str(undo_file)
                errors.append({"settings_path": bad_sp, "error": "Invalid caller-supplied rollback undo record"})
    completed_rollbacks: set[str] = set()
    if migration_id is None:
        completed_rollbacks, hist_err = _completed_rollback_migration_ids(home)
        if hist_err is not None:
            from . import footprint_migration_state as states
            return {
                "status": "partial",
                "results": [],
                "errors": [{"settings_path": str(states.journal_root(home)), "error": hist_err}],
            }
    if migration_id is not None:
        persisted = {
            k: v for k, v in persisted.items()
            if isinstance(v, dict) and v.get("migration_id") == migration_id
        }
    elif completed_rollbacks:
        persisted = {
            k: v for k, v in persisted.items()
            if not (isinstance(v, dict) and v.get("migration_id") in completed_rollbacks)
        }
    if not persisted and not results and not errors:
        return {"status": "unchanged", "results": [], "errors": []}

    ledger = rb.user_ledger_path(suite_root)
    for key, raw_rec in persisted.items():
        try:
            norm_key, rec = _validate_undo_record(key, raw_rec, path=undo_file)
        except rb.UserSettingsRollbackError as exc:
            bad_sp = str(raw_rec.get("settings_path")) if isinstance(raw_rec, dict) and isinstance(raw_rec.get("settings_path"), str) and raw_rec.get("settings_path") else str(key)
            errors.append({"settings_path": bad_sp, "error": str(exc)})
            continue
        raw_sp = str(rec["settings_path"])
        if time.monotonic() >= dl:
            results.append({"action": "pending_lock_budget_exhausted", "settings_path": raw_sp, "changed": False})
            continue
        sp = Path(raw_sp)
        try:
            if not os.path.lexists(sp.parent):
                results.append({"action": "pending_unavailable_profile", "settings_path": raw_sp, "changed": False})
                continue
            rb._require_plain_ancestors_and_leaf(sp.parent, allow_missing=False)
            if not sp.parent.is_dir():
                raise rb.UserSettingsRollbackError(f"Copilot home is not a directory: {sp.parent}")
            removed_file = bool(rec.get("removed_file"))
            if not os.path.lexists(sp) and not removed_file:
                results.append({"action": "pending_unavailable_settings", "settings_path": raw_sp, "changed": False})
                continue
            from contextlib import ExitStack
            from . import _main_marketplace_guards as mm_guards

            def _settle_already_stamped(
                mirror_err: str | None, cache_err: str | None, *, already_locked: bool,
            ) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
                pending_ent = {**rec["entry"], "pending": True, "pending_stamped_value": rec["stamped_value"]}
                live_ent: dict[str, Any] | None = None
                if os.path.lexists(ledger):
                    with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=rb._remaining_timeout(dl, timeout)):
                        live_ent = rb._read_ledger_entries_unlocked(suite_root).get(norm_key)
                if live_ent is None:
                    remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                    return {"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False}, None
                if not _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                    remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                    return {"action": "unchanged", "settings_path": raw_sp, "changed": False}, None
                # Stamp is still owned by this undo record: revert it on validation failure and retain undo.
                val_err = mirror_err or cache_err
                if val_err is not None:
                    reverted = _revert_restamp_for_incompatible_cache(
                        suite_root, sp, norm_key, rec,
                        had_mps_key_before=bool(rec["entry"].get("had_mps_key_before", True)),
                        lock_timeout=max(1.0, rb._remaining_timeout(dl, timeout)),
                        already_locked=already_locked,
                    )
                    if not reverted:
                        missing_now = not os.path.lexists(ledger)
                        if not missing_now:
                            with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=rb._remaining_timeout(dl, timeout)):
                                missing_now = rb._read_ledger_entries_unlocked(suite_root).get(norm_key) is None
                        remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                        return {"action": "preserved_operator_edit" if missing_now else "unchanged", "settings_path": raw_sp, "changed": False}, None
                    return None, {"settings_path": raw_sp, "error": val_err}
                if not os.path.lexists(ledger):
                    remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                    return {"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False}, None
                missing_now = False
                preserved_newer = False
                with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=rb._remaining_timeout(dl, timeout)):
                    entries = rb._read_ledger_entries_unlocked(suite_root) if os.path.lexists(ledger) else {}
                    live_ent = entries.get(norm_key)
                    if live_ent is None:
                        missing_now = True
                    elif not _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                        preserved_newer = True
                    elif not rb._same_json_value(live_ent, rec["entry"]):
                        entries[norm_key] = rec["entry"]
                        rb._write_ledger_entries_unlocked(suite_root, entries)
                remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                if missing_now:
                    return {"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False}, None
                if preserved_newer:
                    return {"action": "unchanged", "settings_path": raw_sp, "changed": False}, None
                return {"action": "restamped", "settings_path": raw_sp, "changed": False}, None

            # Scan cached plugin readers BEFORE acquiring settings.json.lock (honoring dl).
            cache_rev = mm_guards.installed_plugins_cache_revision(sp.parent)
            plugins_fp = mm_guards.installed_plugins_dir_fingerprint(sp.parent)
            cache_issue = mm_guards.verify_profile_cache_for_restamp(sp.parent, deadline=dl)
            main_market = suite_root / "main-marketplace"
            with ExitStack() as stack:
                if os.path.lexists(main_market) and not mm_guards._is_link_or_reparse(main_market) and main_market.is_dir():
                    stack.enter_context(
                        mm_guards.hold_main_marketplace_read_lease(
                            main_market, timeout=rb._remaining_timeout(dl, timeout),
                        )
                    )
                mirror_issue = mm_guards.verify_mirror_for_restamp(
                    suite_root, rec["stamped_value"], rec["entry"], deadline=dl,
                )
                # Lock-free pre-check: classify no-write profiles without creating settings.json.lock.
                pre_existing: dict[str, Any] | None = None
                pre_existed = False
                pre_known = False
                try:
                    _pre_p, pre_existing, pre_existed = rb._read_settings_bounded(sp)
                    pre_known = True
                except rb.UserSettingsRollbackError as pre_exc:
                    if "identity changed during read" not in str(pre_exc):
                        raise
                if pre_known:
                    if not pre_existed and not removed_file:
                        results.append({"action": "pending_unavailable_settings", "settings_path": raw_sp, "changed": False})
                        continue
                    assert pre_existing is not None
                    if any(k != "extraKnownMarketplaces" and k.lower() == "extraknownmarketplaces" for k in pre_existing):
                        remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                        results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                        continue
                    pre_raw_mps = pre_existing.get("extraKnownMarketplaces")
                    if "extraKnownMarketplaces" in pre_existing and not isinstance(pre_raw_mps, dict):
                        raise rb.UserSettingsRollbackError(f"extraKnownMarketplaces must be a JSON object in {sp}")
                    pre_mps = dict(pre_raw_mps) if isinstance(pre_raw_mps, dict) else {}
                    if any(k != PROMOTED_MARKETPLACE_NAME and k.lower() == PROMOTED_MARKETPLACE_NAME for k in pre_mps):
                        remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                        results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                        continue
                    if PROMOTED_MARKETPLACE_NAME in pre_mps and rb._same_json_value(pre_mps[PROMOTED_MARKETPLACE_NAME], rec["stamped_value"]):
                        r_item, e_item = _settle_already_stamped(mirror_issue, cache_issue, already_locked=False)
                        if r_item is not None:
                            results.append(r_item)
                        if e_item is not None:
                            errors.append(e_item)
                        continue
                    pre_matches = (
                        PROMOTED_MARKETPLACE_NAME in pre_mps and rb._same_json_value(pre_mps[PROMOTED_MARKETPLACE_NAME], rec["written_value"])
                        if bool(rec["written_had_prior"])
                        else (PROMOTED_MARKETPLACE_NAME not in pre_mps)
                    )
                    if not pre_matches:
                        remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                        results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                        continue
                    pre_loc_state, pre_loc_err = mm_guards.user_local_declaration_state(sp.parent)
                    if pre_loc_state == "operator_edit":
                        if not pre_existed:
                            _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout))
                        remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                        results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                        continue
                    if pre_loc_state == "error":
                        if not pre_existed:
                            _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout))
                        errors.append({"settings_path": raw_sp, "error": pre_loc_err or "invalid settings.local.json"})
                        continue
                    if mirror_issue is not None:
                        if not pre_existed:
                            _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout))
                        errors.append({"settings_path": raw_sp, "error": mirror_issue})
                        continue
                    if cache_issue is not None:
                        if not pre_existed:
                            _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout))
                        errors.append({"settings_path": raw_sp, "error": cache_issue})
                        continue

                done_profile = False
                for _attempt in range(2):
                    wrote_stamp = False
                    had_mps_key_before = True
                    with rb._settings_mutation_lock(sp, timeout=rb._remaining_timeout(dl, timeout)):
                        fp_in, fp_in_err = _read_strict_footprint(home)
                        if fp_in == "legacy":
                            results.append({"action": "skipped_standing_legacy_footprint", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        if fp_in != "new":
                            errors.append({
                                "settings_path": raw_sp,
                                "error": fp_in_err or "install-footprint selector could not be verified as 'new'",
                            })
                            done_profile = True
                            break
                        prefix, existing, existed = rb._read_settings_bounded(sp)
                        if not existed and not removed_file:
                            results.append({"action": "pending_unavailable_settings", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        if any(k != "extraKnownMarketplaces" and k.lower() == "extraknownmarketplaces" for k in existing):
                            remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                            results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        raw_mps = existing.get("extraKnownMarketplaces")
                        if "extraKnownMarketplaces" in existing and not isinstance(raw_mps, dict):
                            raise rb.UserSettingsRollbackError(f"extraKnownMarketplaces must be a JSON object in {sp}")
                        mps = dict(raw_mps) if isinstance(raw_mps, dict) else {}
                        if any(k != PROMOTED_MARKETPLACE_NAME and k.lower() == PROMOTED_MARKETPLACE_NAME for k in mps):
                            remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                            results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        pending_entry = {**rec["entry"], "pending": True, "pending_stamped_value": rec["stamped_value"]}
                        if PROMOTED_MARKETPLACE_NAME in mps and rb._same_json_value(mps[PROMOTED_MARKETPLACE_NAME], rec["stamped_value"]):
                            r_item, e_item = _settle_already_stamped(mirror_issue, cache_issue, already_locked=True)
                            if r_item is not None:
                                results.append(r_item)
                            if e_item is not None:
                                errors.append(e_item)
                            done_profile = True
                            break
                        matches = (
                            PROMOTED_MARKETPLACE_NAME in mps and rb._same_json_value(mps[PROMOTED_MARKETPLACE_NAME], rec["written_value"])
                            if bool(rec["written_had_prior"])
                            else (PROMOTED_MARKETPLACE_NAME not in mps)
                        )
                        if not matches:
                            remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                            results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        local_state, local_err = mm_guards.user_local_declaration_state(sp.parent)
                        if local_state == "operator_edit":
                            if not existed:
                                _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout), already_locked=True)
                            remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                            results.append({"action": "preserved_operator_edit", "settings_path": raw_sp, "changed": False})
                            done_profile = True
                            break
                        if local_state == "error":
                            if not existed:
                                _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout), already_locked=True)
                            errors.append({"settings_path": raw_sp, "error": local_err or "invalid settings.local.json"})
                            done_profile = True
                            break
                        if mirror_issue is not None:
                            if not existed:
                                _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout), already_locked=True)
                            errors.append({"settings_path": raw_sp, "error": mirror_issue})
                            done_profile = True
                            break
                        if cache_issue is not None:
                            if not existed:
                                _settle_absent_restamp_pending_delete(suite_root, sp, norm_key, rec, lock_timeout=rb._remaining_timeout(dl, timeout), already_locked=True)
                            errors.append({"settings_path": raw_sp, "error": cache_issue})
                            done_profile = True
                            break
                        if mm_guards.installed_plugins_cache_revision(sp.parent) != cache_rev:
                            pass
                        else:
                            had_mps_key_before = "extraKnownMarketplaces" in existing
                            ledger.parent.mkdir(parents=True, exist_ok=True)
                            with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=rb._remaining_timeout(dl, timeout)):
                                entries = rb._read_ledger_entries_unlocked(suite_root) if os.path.lexists(ledger) else {}
                                entries[norm_key] = pending_entry
                                rb._write_ledger_entries_unlocked(suite_root, entries)
                            mps[PROMOTED_MARKETPLACE_NAME] = rec["stamped_value"]
                            rb._write_settings_atomic(sp, prefix, {**existing, "extraKnownMarketplaces": mps})
                            with rb._file_mutation_lock(ledger, rb._LEDGER_THREAD_LOCK, timeout=rb._remaining_timeout(dl, timeout)):
                                entries = rb._read_ledger_entries_unlocked(suite_root) if os.path.lexists(ledger) else {}
                                if norm_key not in entries or rb._same_json_value(entries[norm_key], pending_entry):
                                    entries[norm_key] = rec["entry"]
                                    rb._write_ledger_entries_unlocked(suite_root, entries)
                            wrote_stamp = True
                    if wrote_stamp:
                        post_issue: str | None = None
                        revert_reserve = min(1.0, max(0.0, timeout * 0.25))
                        scan_dl = max(time.monotonic(), dl - revert_reserve)
                        try:
                            if mm_guards.installed_plugins_dir_fingerprint(sp.parent) != plugins_fp:
                                post_issue = mm_guards.verify_profile_cache_for_restamp(sp.parent, deadline=scan_dl)
                        except (rb.UserSettingsRollbackError, OSError, RecursionError) as scan_exc:
                            post_issue = str(scan_exc)
                        if post_issue is not None:
                            _revert_restamp_for_incompatible_cache(
                                suite_root, sp, norm_key, rec,
                                had_mps_key_before=had_mps_key_before,
                                lock_timeout=max(1.0, rb._remaining_timeout(dl, timeout)),
                            )
                            errors.append({"settings_path": raw_sp, "error": post_issue})
                        else:
                            remove_rollback_undo_record(suite_root, norm_key, lock_timeout=rb._remaining_timeout(dl, timeout))
                            results.append({"action": "restamped", "settings_path": raw_sp, "changed": True})
                        done_profile = True
                        break
                    cache_rev = mm_guards.installed_plugins_cache_revision(sp.parent)
                    plugins_fp = mm_guards.installed_plugins_dir_fingerprint(sp.parent)
                    cache_issue = mm_guards.verify_profile_cache_for_restamp(sp.parent, deadline=dl)
                if not done_profile:
                    errors.append({
                        "settings_path": raw_sp,
                        "error": cache_issue or "Installed plugins cache changed concurrently during restamp",
                    })
        except (rb.UserSettingsRollbackError, OSError, RecursionError) as exc:
            if "Timed out waiting for" in str(exc):
                results.append({"action": "pending_lock_budget_exhausted", "settings_path": raw_sp, "changed": False})
            else:
                errors.append({"settings_path": raw_sp, "error": str(exc)})
    pending = any(r.get("action") in rb._pending_actions() for r in results)
    skipped_legacy = sum(1 for r in results if r.get("action") == "skipped_standing_legacy_footprint")
    if errors or pending:
        status = "partial"
    elif skipped_legacy and skipped_legacy == len(results):
        status = "skipped_standing_legacy_footprint"
    elif skipped_legacy:
        status = "partial"
    else:
        status = "ok"
    return {"status": status, "results": results, "errors": errors}


def preview_user_global_marketplace_rollback(home: Path) -> dict[str, Any]:
    """Read-only dry-run preview of pending user-global rollback entries without taking locks."""
    from . import _promoted_user_settings_rollback as rb

    suite_root = home / ".copilot-extensions"
    ledger = rb.user_ledger_path(suite_root)
    if not os.path.lexists(ledger):
        return {"status": "unchanged", "results": [], "errors": []}
    if not rb._is_standing_legacy_footprint(suite_root):
        return {"status": "skipped_standing_new_footprint", "results": [], "errors": []}
    snapshot = rb._read_ledger_entries_unlocked(suite_root)
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for _key, entry in snapshot.items():
        raw_sp = str(entry["settings_path"])
        if not rb._is_valid_settings_target(raw_sp):
            errors.append({"settings_path": raw_sp, "error": f"Invalid settings.json target: {raw_sp}"})
            continue
        settings_path = Path(raw_sp)
        try:
            copilot_home = settings_path.parent
            if not os.path.lexists(copilot_home):
                results.append({"action": "pending_unavailable_profile", "settings_path": raw_sp, "changed": False})
                continue
            rb._require_plain_ancestors_and_leaf(copilot_home, allow_missing=False)
            if not copilot_home.is_dir():
                raise rb.UserSettingsRollbackError(f"Copilot home is not a directory: {copilot_home}")
            prefix, existing, existed = rb._read_settings_bounded(settings_path)
            if not existed:
                act = (
                    "would_retire"
                    if rb._can_retire_pending_delete(entry)
                    else ("unchanged" if rb._can_settle_pending_uncreated(entry, copilot_home) else "pending_unavailable_settings")
                )
                results.append({"action": act, "settings_path": raw_sp, "changed": False})
                continue
            noop = rb._rollback_noop_action(existing, entry, settings_path)
            if noop is not None:
                preview_action = {"retired_absent": "would_retire_absent", "preserved_operator_edit": "would_preserve_operator_edit"}.get(noop, noop)
                results.append({"action": preview_action, "settings_path": raw_sp, "changed": False})
                continue
            had_prior, prior_value = bool(entry.get("had_prior")), entry.get("prior_value")
            if had_prior and (missing_dir := rb._missing_prior_directory(had_prior, prior_value)) is not None:
                results.append(rb._missing_prior_result(raw_sp, missing_dir))
                continue
            updated, new_mps = dict(existing), dict(existing["extraKnownMarketplaces"])
            if had_prior:
                new_mps[PROMOTED_MARKETPLACE_NAME] = prior_value
                updated["extraKnownMarketplaces"] = new_mps
            else:
                new_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
                if new_mps or bool(entry.get("had_mps_key_before", True)):
                    updated["extraKnownMarketplaces"] = new_mps
                else:
                    updated.pop("extraKnownMarketplaces", None)
            if not (not had_prior and not bool(entry.get("existed_before", True)) and not updated and not prefix):
                rb._render_settings(settings_path, prefix, updated)
            results.append({"action": "would_restore_prior" if had_prior else "would_retire", "settings_path": raw_sp, "changed": False})
        except (rb.UserSettingsRollbackError, OSError, RecursionError) as exc:
            errors.append({"settings_path": raw_sp, "error": str(exc)})
    status = "partial" if (errors or any(r["action"] in rb._pending_actions() for r in results)) else "preview"
    return {"status": status, "results": results, "errors": errors}


def preview_user_marketplace_reapply(home: Path) -> dict[str, Any]:
    """Read-only dry-run preview of pending rollback undo entries without taking locks."""
    from . import _promoted_user_settings_rollback as rb

    suite_root = home / ".copilot-extensions"
    undo_file = rollback_undo_path(suite_root)
    if not os.path.lexists(undo_file):
        return {"status": "unchanged", "results": [], "errors": []}
    fp, fp_err = _read_strict_footprint(home)
    if fp == "legacy":
        return {"status": "skipped_standing_legacy_footprint", "results": [], "errors": []}
    if fp != "new":
        return {
            "status": "partial",
            "results": [],
            "errors": [{
                "settings_path": str(suite_root / "install-footprint"),
                "error": fp_err or "install-footprint selector could not be verified as 'new'",
            }],
        }
    snapshot = _read_undo_entries_unlocked(suite_root)
    completed_rollbacks, hist_err = _completed_rollback_migration_ids(home)
    if hist_err is not None:
        from . import footprint_migration_state as states
        return {
            "status": "partial",
            "results": [],
            "errors": [{"settings_path": str(states.journal_root(home)), "error": hist_err}],
        }
    if completed_rollbacks:
        snapshot = {
            k: v for k, v in snapshot.items()
            if not (isinstance(v, dict) and v.get("migration_id") in completed_rollbacks)
        }
    if not snapshot:
        return {"status": "unchanged", "results": [], "errors": []}
    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    for key, raw_rec in snapshot.items():
        try:
            _norm_key, rec = _validate_undo_record(key, raw_rec, path=undo_file)
        except rb.UserSettingsRollbackError as exc:
            bad_sp = str(raw_rec.get("settings_path")) if isinstance(raw_rec, dict) and isinstance(raw_rec.get("settings_path"), str) and raw_rec.get("settings_path") else str(key)
            errors.append({"settings_path": bad_sp, "error": str(exc)})
            continue
        raw_sp = str(rec["settings_path"])
        sp = Path(raw_sp)
        try:
            if not os.path.lexists(sp.parent):
                results.append({"action": "pending_unavailable_profile", "settings_path": raw_sp, "changed": False})
                continue
            rb._require_plain_ancestors_and_leaf(sp.parent, allow_missing=False)
            if not sp.parent.is_dir():
                raise rb.UserSettingsRollbackError(f"Copilot home is not a directory: {sp.parent}")
            prefix, existing, existed = rb._read_settings_bounded(sp)
            if not existed and not bool(rec.get("removed_file")):
                results.append({"action": "pending_unavailable_settings", "settings_path": raw_sp, "changed": False})
                continue
            if any(k != "extraKnownMarketplaces" and k.lower() == "extraknownmarketplaces" for k in existing):
                results.append({"action": "would_preserve_operator_edit", "settings_path": raw_sp, "changed": False})
                continue
            raw_mps = existing.get("extraKnownMarketplaces")
            if "extraKnownMarketplaces" in existing and not isinstance(raw_mps, dict):
                raise rb.UserSettingsRollbackError(f"extraKnownMarketplaces must be a JSON object in {sp}")
            mps = dict(raw_mps) if isinstance(raw_mps, dict) else {}
            if any(k != PROMOTED_MARKETPLACE_NAME and k.lower() == PROMOTED_MARKETPLACE_NAME for k in mps):
                results.append({"action": "would_preserve_operator_edit", "settings_path": raw_sp, "changed": False})
                continue
            from . import _main_marketplace_guards as mm_guards

            if PROMOTED_MARKETPLACE_NAME in mps and rb._same_json_value(mps[PROMOTED_MARKETPLACE_NAME], rec["stamped_value"]):
                ledger = rb.user_ledger_path(suite_root)
                live_ent = rb._read_ledger_entries_unlocked(suite_root).get(_norm_key) if os.path.lexists(ledger) else None
                pending_ent = {**rec["entry"], "pending": True, "pending_stamped_value": rec["stamped_value"]}
                if live_ent is None:
                    results.append({"action": "would_preserve_operator_edit", "settings_path": raw_sp, "changed": False})
                    continue
                if not _is_owned_restamp_ledger(live_ent, rec, pending_ent):
                    results.append({"action": "unchanged", "settings_path": raw_sp, "changed": False})
                    continue
                mirror_issue = mm_guards.mirror_ready_for_restamp(suite_root, rec["stamped_value"], rec["entry"], sp.parent)
                if mirror_issue is not None:
                    errors.append({"settings_path": raw_sp, "error": mirror_issue})
                    continue
                results.append({"action": "would_restore_ledger", "settings_path": raw_sp, "changed": False})
                continue
            matches = (
                PROMOTED_MARKETPLACE_NAME in mps and rb._same_json_value(mps[PROMOTED_MARKETPLACE_NAME], rec["written_value"])
                if bool(rec["written_had_prior"])
                else (PROMOTED_MARKETPLACE_NAME not in mps)
            )
            if not matches:
                results.append({"action": "would_preserve_operator_edit", "settings_path": raw_sp, "changed": False})
                continue

            local_state, local_err = mm_guards.user_local_declaration_state(sp.parent)
            if local_state == "operator_edit":
                results.append({"action": "would_preserve_operator_edit", "settings_path": raw_sp, "changed": False})
                continue
            if local_state == "error":
                errors.append({"settings_path": raw_sp, "error": local_err or "invalid settings.local.json"})
                continue
            mirror_issue = mm_guards.mirror_ready_for_restamp(suite_root, rec["stamped_value"], rec["entry"], sp.parent)
            if mirror_issue is not None:
                errors.append({"settings_path": raw_sp, "error": mirror_issue})
                continue
            rb._render_settings(sp, prefix, {**existing, "extraKnownMarketplaces": {**mps, PROMOTED_MARKETPLACE_NAME: rec["stamped_value"]}})
            results.append({"action": "would_restamp", "settings_path": raw_sp, "changed": False})
        except (rb.UserSettingsRollbackError, OSError, RecursionError) as exc:
            errors.append({"settings_path": raw_sp, "error": str(exc)})
    status = "partial" if (errors or any(r["action"] in rb._pending_actions() for r in results)) else "preview"
    return {"status": status, "results": results, "errors": errors}


def reapply_user_marketplace_serialized(
    home: Path,
    *,
    owner_session: str | None = None,
    lock_timeout: float = 5.0,
    migration_id: str | None = None,
) -> dict[str, Any]:
    """Run persisted rollback-undo restamping serialized against ``footprint migrate`` maintenance."""
    from .footprint_migration import Maintenance

    suite_root = home / ".copilot-extensions"
    if not os.path.lexists(rollback_undo_path(suite_root)):
        return {"status": "unchanged", "results": [], "errors": []}
    fp, fp_err = _read_strict_footprint(home)
    if fp == "legacy":
        return {"status": "skipped_standing_legacy_footprint", "results": [], "errors": []}
    if fp != "new":
        return {
            "status": "error",
            "results": [],
            "errors": [{
                "settings_path": str(suite_root / "install-footprint"),
                "error": fp_err or "install-footprint selector could not be verified as 'new'",
            }],
        }
    session = owner_session or os.environ.get("COPILOT_AGENT_SESSION_ID") or f"reapply-user-marketplace-{os.getpid()}"
    maint = Maintenance(home, session, "reapply pending user-global marketplace settings")
    try:
        try:
            maint.enter(60)
        except Exception as exc:  # noqa: BLE001 - distinguish acquisition refusal from post-token setup failure
            if maint.token is None:
                return {
                    "status": "maintenance_active",
                    "results": [],
                    "errors": [{"error": f"migration maintenance active: {exc}"}],
                }
            return {
                "status": "error",
                "results": [],
                "errors": [{"error": f"migration maintenance setup failed: {exc}"}],
            }
        return reapply_user_marketplace_after_failed_rollback(
            home, timeout=lock_timeout, migration_id=migration_id,
        )
    finally:
        if maint.token is not None:
            maint.release()


def settle_rollback_undo(
    home: Path, *, side: str, outgoing: bool, migration_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Clear owning undo after a verified legacy rollback or retry pending restamps when reverted to ``new``."""
    if not outgoing and side == "legacy":
        if migration_id is not None:
            clear_verified_legacy_rollback_undo(home, migration_id=migration_id)
        return None, None
    if outgoing and side == "new" and os.path.lexists(rollback_undo_path(home / ".copilot-extensions")):
        retry_rs = reapply_user_marketplace_serialized(home, migration_id=migration_id)
        note = (
            "user-global marketplace restamp after failed rollback incomplete; "
            "run 'worktree-manager footprint migrate --reapply-user-marketplace' once profiles are available and idle"
            if retry_rs.get("status") not in ("ok", "unchanged")
            else None
        )
        return retry_rs, note
    return None, None

