"""Ledger-capable user-global ``settings.json`` rollback for ``footprint migrate --rollback``."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shlex
import stat
import sys
import tempfile
import threading
import time
from typing import Any, BinaryIO

from plugin_activation.state import (
    PluginStateError,
    open_binary_shared,
    replace_file_shared,
    settings_mutation_lock as _shared_settings_mutation_lock,
)
from plugin_resolve import PROMOTED_MARKETPLACE_NAME
from plugin_resolve.promoted_override import INSTALL_FOOTPRINT_FILE

USER_LEDGER_FILE_NAME = "promoted-user-marketplace.json"
USER_LEDGER_SCHEMA = "copilot-extensions.promoted-user-marketplace"
USER_LEDGER_VERSION = 1
MAX_SETTINGS_BYTES = 2 * 1024 * 1024
MAX_LEDGER_BYTES = 65536

_LEDGER_THREAD_LOCK = threading.Lock()
_BANNER_PREFIX_RE = re.compile(
    r"^(?:[ \t]*(?://[^\r\n]*)?(?:\r\n|\r|\n))+(?:[ \t]*//[^\r\n]*$)?|^[ \t]*//[^\r\n]*$"
)
_ABS_WIN_RE = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")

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


class UserSettingsRollbackError(RuntimeError):
    """Raised when user-global settings rollback cannot proceed safely."""


def user_ledger_path(suite_root: Path) -> Path:
    return suite_root / "agent-worktrees" / USER_LEDGER_FILE_NAME


def _is_fully_qualified(raw: str) -> bool:
    if os.name == "nt":
        return bool(_ABS_WIN_RE.match(raw))
    return raw.startswith("/")


def _normalize_settings_key(settings_path: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(settings_path))))


def _require_plain_ancestors_and_leaf(path: Path, *, allow_missing: bool = False) -> None:
    if ".." in path.parts:
        raise UserSettingsRollbackError(f"Path must not contain parent traversal: {path}")
    for candidate in reversed((path, *path.parents)):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise UserSettingsRollbackError(f"Refusing linked/reparse path: {candidate}")
    if not allow_missing:
        try:
            info = path.lstat()
        except FileNotFoundError as exc:
            raise UserSettingsRollbackError(f"Missing path: {path}") from exc
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise UserSettingsRollbackError(f"Refusing linked/reparse path: {path}")


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise UserSettingsRollbackError(f"Duplicate JSON key: {key!r}")
        out[key] = value
    return out


def _missing_prior_directory(had_prior: bool, prior_value: Any) -> str | None:
    if not had_prior or not isinstance(prior_value, dict):
        return None
    src = prior_value.get("source")
    if not isinstance(src, dict) or str(src.get("source", "")).strip().lower() not in {"directory", "local"}:
        return None
    raw_p = src.get("path")
    if not isinstance(raw_p, str) or not raw_p.strip():
        return None
    cand = Path(raw_p)
    try:
        _require_plain_ancestors_and_leaf(cand, allow_missing=False)
        return None if cand.is_dir() else raw_p
    except (UserSettingsRollbackError, OSError):
        return raw_p


def _missing_prior_result(raw_sp: str, missing_dir: str) -> dict[str, Any]:
    return {
        "action": "pending_missing_prior_directory",
        "settings_path": raw_sp,
        "changed": False,
        "missing_prior_directory": missing_dir,
        "remediation": (
            f"Prior marketplace directory no longer exists ({missing_dir}). "
            "Restore that directory or update extraKnownMarketplaces.copilot-extensions in "
            f"{raw_sp} to your desired source (for example github:ThomasMichon/copilot-extensions), "
            "then re-run 'worktree-manager footprint migrate --restore-user-marketplace'."
        ),
    }


def _pending_actions() -> tuple[str, ...]:
    return (
        "pending_unavailable_profile",
        "pending_unavailable_settings",
        "pending_missing_prior_directory",
        "pending_lock_budget_exhausted",
    )


def _remaining_timeout(deadline: float | None, cap: float) -> float:
    return cap if deadline is None else max(0.0, min(cap, deadline - time.monotonic()))


def _same_json_value(left: Any, right: Any) -> bool:
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_json_value(left[k], right[k]) for k in left
        )
    if isinstance(left, list):
        return len(left) == len(right) and all(
            _same_json_value(a, b) for a, b in zip(left, right)
        )
    return bool(left == right)


def _fsync_directory(path: Path) -> None:
    if sys.platform == "win32":
        return
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _is_standing_legacy_footprint(suite_root: Path) -> bool:
    """True only when ``<suite_root>/install-footprint`` is absent or explicitly ``legacy``."""
    selector = suite_root / INSTALL_FOOTPRINT_FILE
    if not os.path.lexists(selector):
        return True
    try:
        info = selector.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & 0x400
            or not stat.S_ISREG(info.st_mode)
            or info.st_size > 32
        ):
            return False
        return selector.read_text(encoding="utf-8-sig").strip().lower() == "legacy"
    except (OSError, UnicodeError):
        return False


@contextmanager
def _file_mutation_lock(
    target_path: Path,
    thread_lock: threading.Lock,
    *,
    timeout: float = 5.0,
) -> Iterator[None]:
    lock_path = target_path.with_name(f"{target_path.name}.lock")
    _require_plain_ancestors_and_leaf(target_path.parent, allow_missing=False)
    _require_plain_ancestors_and_leaf(lock_path, allow_missing=True)
    deadline = time.monotonic() + timeout
    if not thread_lock.acquire(timeout=timeout):
        raise UserSettingsRollbackError(f"Timed out waiting for lock: {lock_path}")
    stream: BinaryIO | None = None
    locked = False
    try:
        if os.path.lexists(lock_path):
            info = lock_path.lstat()
            if not stat.S_ISREG(info.st_mode):
                raise UserSettingsRollbackError(f"Lock target is not a regular file: {lock_path}")
        stream = lock_path.open("a+b")
        while True:
            try:
                _lock_byte(stream)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise UserSettingsRollbackError(
                        f"Timed out waiting for lock: {lock_path}"
                    ) from exc
                time.sleep(0.02)
        yield
    finally:
        if locked and stream is not None:
            try:
                _unlock_byte(stream)
            except OSError:
                pass
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
        thread_lock.release()


@contextmanager
def _settings_mutation_lock(settings_path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    """Serialize ``settings.json`` updates via the shared ``settings.json.lock`` sidecar."""
    try:
        with _shared_settings_mutation_lock(settings_path, timeout=timeout):
            yield
    except PluginStateError as exc:
        raise UserSettingsRollbackError(str(exc)) from exc


def _read_regular_json_bounded(path: Path, *, max_bytes: int, label: str) -> dict[str, Any]:
    _require_plain_ancestors_and_leaf(path, allow_missing=False)
    try:
        lstat_info = path.lstat()
        if not stat.S_ISREG(lstat_info.st_mode):
            raise UserSettingsRollbackError(f"{label} is not a regular file: {path}")
        if lstat_info.st_size > max_bytes:
            raise UserSettingsRollbackError(f"{label} exceeds size limit: {path}")
        flags = (
            os.O_RDONLY
            | getattr(os, "O_BINARY", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_NOFOLLOW", 0)
        )
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as stream:
            fstat_info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(fstat_info.st_mode)
                or (lstat_info.st_dev, lstat_info.st_ino) != (fstat_info.st_dev, fstat_info.st_ino)
            ):
                raise UserSettingsRollbackError(f"{label} identity changed during read: {path}")
            raw = stream.read(max_bytes + 1)
    except UserSettingsRollbackError:
        raise
    except OSError as exc:
        raise UserSettingsRollbackError(f"Failed to read {label} {path}: {exc}") from exc
    if len(raw) > max_bytes:
        raise UserSettingsRollbackError(f"{label} exceeds size limit: {path}")
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object_pairs)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise UserSettingsRollbackError(f"Malformed {label} JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise UserSettingsRollbackError(f"Invalid {label}: expected JSON object in {path}")
    return data


def _read_settings_bounded(path: Path) -> tuple[str, dict[str, Any], bool]:
    _require_plain_ancestors_and_leaf(path, allow_missing=True)
    if not os.path.lexists(path):
        return "", {}, False
    lstat_info = path.lstat()
    if not stat.S_ISREG(lstat_info.st_mode):
        raise UserSettingsRollbackError(f"Settings target is not a regular file: {path}")
    if lstat_info.st_size > MAX_SETTINGS_BYTES:
        raise UserSettingsRollbackError(f"Settings file exceeds {MAX_SETTINGS_BYTES} byte limit: {path}")
    with open_binary_shared(path, nonblocking=True) as stream:
        fstat_info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(fstat_info.st_mode)
            or (lstat_info.st_dev, lstat_info.st_ino) != (fstat_info.st_dev, fstat_info.st_ino)
        ):
            raise UserSettingsRollbackError(f"Settings file identity changed during read: {path}")
        raw_bytes = stream.read(MAX_SETTINGS_BYTES + 1)
    if len(raw_bytes) > MAX_SETTINGS_BYTES:
        raise UserSettingsRollbackError(f"Settings file exceeds {MAX_SETTINGS_BYTES} byte limit: {path}")
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeError as exc:
        raise UserSettingsRollbackError(f"Invalid UTF-8 in {path}: {exc}") from exc
    match = _BANNER_PREFIX_RE.match(text)
    prefix = text[: match.end()] if match is not None else ""
    body = text[match.end() :] if match is not None else text
    if not body.strip():
        return prefix, {}, True
    try:
        parsed = json.loads(body, object_pairs_hook=_unique_object_pairs)
    except (ValueError, RecursionError) as exc:
        raise UserSettingsRollbackError(f"Malformed JSON in {path}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise UserSettingsRollbackError(f"Expected a JSON object in {path}")
    return prefix, parsed, True


def _render_settings(path: Path, prefix: str, data: dict[str, Any]) -> bytes:
    try:
        serialized = json.dumps(data, indent=2, allow_nan=False)
    except ValueError as exc:
        raise UserSettingsRollbackError(
            f"Refusing to write non-finite JSON values to {path}: {exc}"
        ) from exc
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix = prefix + "\n"
    rendered = (prefix + serialized + "\n").encode("utf-8")
    if len(rendered) > MAX_SETTINGS_BYTES:
        raise UserSettingsRollbackError(
            f"Rendered settings exceed {MAX_SETTINGS_BYTES} byte limit: {path}"
        )
    return rendered


def _write_settings_atomic(path: Path, prefix: str, data: dict[str, Any]) -> None:
    rendered = _render_settings(path, prefix, data)
    _require_plain_ancestors_and_leaf(path.parent, allow_missing=False)
    _require_plain_ancestors_and_leaf(path, allow_missing=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(rendered)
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


def _is_valid_settings_target(raw: str) -> bool:
    """True only for an absolute ``settings.json`` path without parent traversal."""
    if not _is_fully_qualified(raw):
        return False
    candidate = Path(raw)
    return ".." not in candidate.parts and candidate.name == "settings.json"


def _validate_ledger_entry(
    entry: dict[str, Any], *, path: Path, expected_key: str | None = None, _allow_restore: bool = True,
) -> tuple[str, dict[str, Any]]:
    raw_sp = entry.get("settings_path")
    if not isinstance(raw_sp, str) or not raw_sp.strip():
        raise UserSettingsRollbackError(f"Missing settings_path in user ledger entry: {path}")
    if not _is_valid_settings_target(raw_sp):
        raise UserSettingsRollbackError(f"Refusing non-settings.json or traversal target in user ledger: {raw_sp!r} ({path})")
    norm_key = _normalize_settings_key(Path(raw_sp))
    if expected_key is not None and norm_key != expected_key:
        raise UserSettingsRollbackError(f"Mismatched user ledger key for {raw_sp!r} in {path}")
    had_prior = entry.get("had_prior")
    if type(had_prior) is not bool or "prior_value" not in entry:
        raise UserSettingsRollbackError(f"Invalid had_prior/prior_value field in user ledger entry: {path}")
    prior_value = entry["prior_value"]
    if bool(had_prior) != (prior_value is not None) or entry.get("stamped_value") is None:
        raise UserSettingsRollbackError(f"Inconsistent had_prior/prior_value/stamped_value in {path}")
    pending, existed_before, had_mps_before, pdel = entry.get("pending", False), entry.get("existed_before", True), entry.get("had_mps_key_before", True), entry.get("pending_delete", False)
    if type(pending) is not bool or type(existed_before) is not bool or type(had_mps_before) is not bool or type(pdel) is not bool or (pending and entry.get("pending_stamped_value") is None):
        raise UserSettingsRollbackError(f"Invalid pending/existed_before/had_mps_key_before/pending_delete field in {path}")
    validated: dict[str, Any] = {
        "settings_path": raw_sp, "had_prior": had_prior, "prior_value": prior_value,
        "stamped_value": entry["stamped_value"], "pending": pending,
        "existed_before": existed_before, "had_mps_key_before": had_mps_before,
    }
    if pdel: validated["pending_delete"] = True
    if pending: validated["pending_stamped_value"] = entry["pending_stamped_value"]
    if (us := entry.get("upstream_source")) is not None:
        if not isinstance(us, dict): raise UserSettingsRollbackError(f"Invalid upstream_source in {path}")
        validated["upstream_source"] = us
    if (ur := entry.get("upstream_repo")) is not None:
        if not isinstance(ur, str) or not ur.strip(): raise UserSettingsRollbackError(f"Invalid upstream_repo in {path}")
        validated["upstream_repo"] = ur
    if (pdid := entry.get("profile_dir_id")) is not None:
        if not (isinstance(pdid, list) and len(pdid) == 2 and all(type(x) is int and x >= 0 for x in pdid) and pdid[1] != 0):
            raise UserSettingsRollbackError(f"Invalid profile_dir_id in {path}")
        validated["profile_dir_id"] = list(pdid)
    if (re_raw := entry.get("restore_entry")) is not None:
        if not pdel or not _allow_restore or not isinstance(re_raw, dict):
            raise UserSettingsRollbackError(f"Invalid restore_entry in {path}")
        validated["restore_entry"] = _validate_ledger_entry(re_raw, path=path, expected_key=norm_key, _allow_restore=False)[1]
    if (wid := entry.get("write_id")) is not None:
        if not isinstance(wid, str) or not wid.strip(): raise UserSettingsRollbackError(f"Invalid write_id in {path}")
        validated["write_id"] = wid
    return norm_key, validated


def _read_ledger_entries_unlocked(suite_root: Path) -> dict[str, dict[str, Any]]:
    path = user_ledger_path(suite_root)
    if not os.path.lexists(path):
        return {}
    data = _read_regular_json_bounded(path, max_bytes=MAX_LEDGER_BYTES, label="user marketplace ledger")
    if (
        data.get("schema") != USER_LEDGER_SCHEMA
        or type(data.get("version")) is not int
        or data["version"] != USER_LEDGER_VERSION
    ):
        raise UserSettingsRollbackError(f"Invalid user marketplace ledger schema or version: {path}")
    raw_entries = data.get("entries")
    if raw_entries is not None:
        if not isinstance(raw_entries, dict):
            raise UserSettingsRollbackError(f"Invalid user marketplace ledger entries: {path}")
        normalized: dict[str, dict[str, Any]] = {}
        for key, entry in raw_entries.items():
            if not isinstance(key, str) or not isinstance(entry, dict):
                raise UserSettingsRollbackError(f"Invalid user marketplace ledger entry: {path}")
            norm_key, validated = _validate_ledger_entry(entry, path=path, expected_key=key)
            normalized[norm_key] = validated
        return normalized
    norm_key, validated = _validate_ledger_entry(data, path=path)
    return {norm_key: validated}


def _write_ledger_entries_unlocked(suite_root: Path, entries: dict[str, dict[str, Any]]) -> None:
    path = user_ledger_path(suite_root)
    if not entries:
        if os.path.lexists(path):
            _require_plain_ancestors_and_leaf(path, allow_missing=False)
            path.unlink()
            _fsync_directory(path.parent)
        return
    record: dict[str, Any] = {
        "schema": USER_LEDGER_SCHEMA,
        "version": USER_LEDGER_VERSION,
        "entries": entries,
    }
    try:
        payload = (json.dumps(record, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    except ValueError as exc:
        raise UserSettingsRollbackError(
            f"Refusing to write non-finite JSON values to user ledger {path}: {exc}"
        ) from exc
    if len(payload) > MAX_LEDGER_BYTES:
        raise UserSettingsRollbackError(f"User marketplace ledger exceeds size limit: {path}")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file_shared(tmp_path, path)
    finally:
        if os.path.lexists(tmp_path):
            try:
                tmp_path.unlink()
            except OSError:
                pass


_VERSION_TOKEN_RE = re.compile(r"^[0-9][0-9A-Za-z._+-]*$")
_PINNED_SLOT_RE = re.compile(r"""['"]([^'"\r\n]+[\\/]versions[\\/][0-9][0-9A-Za-z._+-]*)(?:[\\/][^'"\r\n]*)?['"]""")
_SH_DEFAULT_ROOT_RE = re.compile(r"""^\[ -n "\$root" \] \|\| root=(.+)$""", re.MULTILINE)
_SH_FALLBACK_HOME_RE = re.compile(r"""^root="\$\{AGENT_WORKTREES_ROOT:-\$HOME/([^"}\r\n]+)\}"$""", re.MULTILINE)
_EMBEDDED_ROOT_RE = re.compile(
    r"""(?:\$root\s*=\s*|AGENT_WORKTREES_ROOT\s*=\s*|set\s+"?AGENT_WORKTREES_ROOT=)['"]?([^'"\r\n;]+)['"]?"""
)


def _extract_launcher_app_root(
    text: str, *, home: Path, env: Mapping[str, str] | None,
) -> Path | None:
    raw_env_root = (env or {}).get("AGENT_WORKTREES_ROOT", "").strip()
    if raw_env_root:
        cand = Path(raw_env_root)
        if cand.is_absolute():
            return cand
    sh_default = _SH_DEFAULT_ROOT_RE.search(text)
    if sh_default is not None:
        try:
            tokens = shlex.split(sh_default.group(1).strip())
        except ValueError:
            tokens = []
        if len(tokens) == 1 and tokens[0] and "$" not in tokens[0]:
            cand = Path(tokens[0])
            if cand.is_absolute():
                return cand
    sh_home = _SH_FALLBACK_HOME_RE.search(text)
    if sh_home is not None:
        rel = sh_home.group(1).strip()
        if rel and ".." not in Path(rel).parts:
            return home / rel
    for match in _EMBEDDED_ROOT_RE.finditer(text):
        token = match.group(1).strip()
        if token and "$" not in token and "%" not in token:
            cand = Path(token)
            if cand.is_absolute():
                return cand
    return None


def _slot_launcher_executable(slot: Path) -> Path | None:
    """Return the pinned executable launcher inside ``slot`` when present."""
    names = ("agent-worktrees.ps1", "agent-worktrees.cmd") if os.name == "nt" else ("agent-worktrees", "agent-worktrees.sh")
    for base in (slot, slot / "bin"):
        for name in names:
            cand = base / name
            if cand.is_file():
                return cand
    return None


def _venv_from_launcher(launcher: Path) -> Path | None:
    """Return the owning ``.venv`` for a launcher inside a venv, at a slot root, or under ``bin/``."""
    if launcher.parent.name in {"Scripts", "bin"}:
        vc = launcher.parent.parent
        if (vc / "pyvenv.cfg").is_file() and (vc / ("Lib" if os.name == "nt" else "lib")).is_dir():
            return vc
    for cand in (launcher.parent, launcher.parent.parent if launcher.parent.name in {"bin", "Scripts"} else None):
        if cand is not None and ((cand / ".venv").is_dir() or cand.parent.name == "versions"):
            return cand / ".venv"
    return None


def _selected_slot_for_launcher(
    launcher: Path,
    *,
    home: Path,
    env: Mapping[str, str] | None = None,
) -> tuple[Path | None, Path | None]:
    """Return ``(pinned_executable, venv_root)`` for the exact slot ``launcher`` executes."""
    if (venv_root := _venv_from_launcher(launcher)) is not None:
        return launcher, venv_root

    try:
        if not launcher.is_file() or launcher.stat().st_size > 65536:
            return None, None
        text = launcher.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, None

    pinned_match = _PINNED_SLOT_RE.search(text)
    if pinned_match is not None:
        raw_slot = pinned_match.group(1).strip()
        if raw_slot and "$" not in raw_slot and "%" not in raw_slot:
            slot_path = Path(raw_slot)
            if slot_path.is_absolute():
                pinned_exec = _slot_launcher_executable(slot_path)
                return pinned_exec, slot_path / ".venv"

    if "current-version" not in text:
        return None, None
    app_root = _extract_launcher_app_root(text, home=home, env=env)
    if app_root is None:
        return None, None
    current_file = app_root / "current-version"
    try:
        if not current_file.is_file() or current_file.stat().st_size > 256:
            return None, None
        version = current_file.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None, None
    if not _VERSION_TOKEN_RE.fullmatch(version):
        return None, None
    slot_path = app_root / "versions" / version
    pinned_exec = _slot_launcher_executable(slot_path)
    return pinned_exec, slot_path / ".venv"


def _venv_has_capability(venv_root: Path | None, rel_path: str, contract: str, capability: str) -> bool:
    if venv_root is None or not venv_root.is_dir():
        return False
    pattern = f"Lib/site-packages/{rel_path}" if os.name == "nt" else f"lib/python*/site-packages/{rel_path}"
    try:
        paths = list(venv_root.glob(pattern))
        if len(paths) != 1:
            return False
        desc = paths[0]
        if not desc.resolve().is_relative_to(venv_root.resolve()) or desc.stat().st_size > 65536:
            return False
        data = json.loads(desc.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        isinstance(data, dict)
        and data.get("contract") == contract
        and type(data.get("version")) is int
        and data["version"] == 1
        and isinstance(data.get("capabilities"), list)
        and capability in data["capabilities"]
    )


def _venv_declares_include_user_settings(venv_root: Path | None) -> bool:
    return _venv_has_capability(
        venv_root,
        "agent_worktrees/refresh-promoted-overlays-v1.json",
        "agent-worktrees.refresh-promoted-overlays",
        "include-user-settings",
    )


def resolve_pinned_launcher_with_capability(
    launcher: Path, *, home: Path, side: str = "new", env: Mapping[str, str] | None = None,
) -> tuple[Path, bool]:
    _ = side
    pinned_exec, venv_root = _selected_slot_for_launcher(launcher, home=home, env=env)
    if pinned_exec is not None and _venv_declares_include_user_settings(venv_root):
        return pinned_exec, True
    return launcher, False


def manager_launcher_supports_user_rollback(launcher: Path | None) -> bool:
    if launcher is None or not launcher.is_file():
        return False
    return _venv_has_capability(
        _venv_from_launcher(launcher),
        "worktree_manager/data/user-marketplace-rollback-v1.json",
        "worktree-manager.user-marketplace-rollback",
        "promoted-user-marketplace-rollback",
    )


def format_launcher_command(launcher: Path, arguments: str) -> str:
    """Format a copy-pasteable shell invocation for ``launcher`` (handling spaces in paths)."""
    raw = str(launcher)
    if os.name == "nt":
        escaped = raw.replace("'", "''")
        return f"& '{escaped}' {arguments}"
    return f"{shlex.quote(raw)} {arguments}"


def launcher_supports_include_user_settings(
    launcher: Path,
    *,
    home: Path,
    side: str = "new",
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the exact pinned runtime slot selected by ``launcher`` declares ``include-user-settings``."""
    _exec_launcher, supported = resolve_pinned_launcher_with_capability(
        launcher, home=home, side=side, env=env,
    )
    return supported


def _entry_matches_live_stamp(current: Any, entry: dict[str, Any]) -> bool:
    if current is None:
        return False
    if _same_json_value(current, entry.get("stamped_value")):
        return True
    if bool(entry.get("pending")) and "pending_stamped_value" in entry:
        return _same_json_value(current, entry.get("pending_stamped_value"))
    return False


def _remove_ledger_entry(
    suite_root: Path, expected: Mapping[str, tuple[Mapping[str, Any], dict[str, Any] | None]], *, lock_timeout: float,
) -> None:
    ledger = user_ledger_path(suite_root)
    if not expected or not os.path.lexists(ledger):
        return
    with _file_mutation_lock(ledger, _LEDGER_THREAD_LOCK, timeout=lock_timeout):
        entries = _read_ledger_entries_unlocked(suite_root)
        changed = False
        for k, (exp, repl) in expected.items():
            if k in entries and _same_json_value(entries[k], exp):
                if repl is None: entries.pop(k, None)
                else: entries[k] = repl
                changed = True
        if changed:
            _write_ledger_entries_unlocked(suite_root, entries)


def _can_retire_pending_delete(entry: Mapping[str, Any]) -> bool:
    return bool(entry.get("pending_delete")) and not bool(entry.get("had_prior")) and not bool(entry.get("existed_before", True))


def _pending_delete_outcome(entry: Mapping[str, Any], copilot_home: Path) -> tuple[str, dict[str, Any] | None]:
    restore = entry.get("restore_entry")
    if not isinstance(restore, dict): return "retired", None
    if _can_settle_pending_uncreated(restore, copilot_home): return "unchanged", None
    return "pending_unavailable_settings", restore


def _can_settle_pending_uncreated(entry: Mapping[str, Any], copilot_home: Path) -> bool:
    if not (bool(entry.get("pending")) and not bool(entry.get("had_prior")) and not bool(entry.get("existed_before", True))):
        return False
    rec_id = entry.get("profile_dir_id")
    if not (isinstance(rec_id, list) and len(rec_id) == 2 and all(type(x) is int and x >= 0 for x in rec_id) and rec_id[1] != 0):
        return False
    try:
        st = copilot_home.lstat()
        return stat.S_ISDIR(st.st_mode) and st.st_ino != 0 and [int(st.st_dev), int(st.st_ino)] == rec_id
    except OSError:
        return False


def _retire_absent_pending_delete(suite_root: Path, ledger: Path, key: str, settings_path: Path, timeout: float) -> str:
    with _file_mutation_lock(ledger, _LEDGER_THREAD_LOCK, timeout=timeout):
        if not _is_standing_legacy_footprint(suite_root): return "skipped_standing_new_footprint"
        live_entries = _read_ledger_entries_unlocked(suite_root)
        le = live_entries.get(key)
        if le is None: return "unchanged"
        if not os.path.lexists(settings_path) and _can_retire_pending_delete(le):
            _fsync_directory(settings_path.parent)
            act, repl = _pending_delete_outcome(le, settings_path.parent)
            if repl is None: live_entries.pop(key, None)
            else: live_entries[key] = repl
            _write_ledger_entries_unlocked(suite_root, live_entries)
            return act
        return "pending_unavailable_settings"


def _rollback_noop_action(existing: Mapping[str, Any], entry: Mapping[str, Any], settings_path: Path) -> str | None:
    if any(k != "extraKnownMarketplaces" and k.lower() == "extraknownmarketplaces" for k in existing): return "preserved_operator_edit"
    raw_mps = existing.get("extraKnownMarketplaces")
    if raw_mps is None: return "retired_absent"
    if not isinstance(raw_mps, dict): raise UserSettingsRollbackError(f"extraKnownMarketplaces must be a JSON object in {settings_path}")
    if any(k != PROMOTED_MARKETPLACE_NAME and k.lower() == PROMOTED_MARKETPLACE_NAME for k in raw_mps): return "preserved_operator_edit"
    current = raw_mps.get(PROMOTED_MARKETPLACE_NAME)
    if _entry_matches_live_stamp(current, dict(entry)): return None
    had_prior, prior_value = bool(entry.get("had_prior")), entry.get("prior_value")
    at_prior = bool(entry.get("pending")) and ((not had_prior and current is None) or (had_prior and _same_json_value(current, prior_value)))
    return "unchanged" if at_prior else "preserved_operator_edit"


def rollback_user_global_marketplace_from_ledger(
    home: Path, *, lock_timeout: float = 5.0, deadline: float | None = None,
    undo_records: list[dict[str, Any]] | None = None, persist_undo: bool = False, migration_id: str | None = None,
) -> dict[str, Any]:
    """Restore every profile recorded in ``<home>/.copilot-extensions/agent-worktrees/promoted-user-marketplace.json``."""
    import copy

    suite_root = home / ".copilot-extensions"
    ledger = user_ledger_path(suite_root)
    if not os.path.lexists(ledger):
        return {"status": "unchanged", "results": [], "errors": []}
    if not _is_standing_legacy_footprint(suite_root):
        return {"status": "skipped_standing_new_footprint", "results": [], "errors": []}

    rem0 = _remaining_timeout(deadline, lock_timeout)
    if deadline is not None and rem0 <= 0:
        return {"status": "partial", "results": [], "errors": [{"error": "rollback user-marketplace lock deadline reached"}]}
    with _file_mutation_lock(ledger, _LEDGER_THREAD_LOCK, timeout=rem0):
        cached_entries = _read_ledger_entries_unlocked(suite_root)
        st0 = ledger.lstat()
        ledger_tok: tuple[int, int, int, int] | None = (st0.st_dev, st0.st_ino, st0.st_mtime_ns, st0.st_size)

    def _ledger_stat_tok() -> tuple[int, int, int, int] | None:
        try:
            st = ledger.lstat()
            return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None

    results: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    retired_entries: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    try:
        for key in list(cached_entries):
            initial_entry = cached_entries.get(key)
            if initial_entry is None:
                continue
            raw_sp = str(initial_entry["settings_path"])
            if not _is_valid_settings_target(raw_sp):
                errors.append({"settings_path": raw_sp, "error": f"Refusing non-settings.json or traversal target: {raw_sp}"})
                continue
            if deadline is not None and time.monotonic() >= deadline:
                results.append({"action": "pending_lock_budget_exhausted", "settings_path": raw_sp, "changed": False})
                continue
            settings_path = Path(raw_sp)
            try:
                copilot_home = settings_path.parent
                if not os.path.lexists(copilot_home):
                    if not _is_standing_legacy_footprint(suite_root):
                        results.append({"action": "skipped_standing_new_footprint", "settings_path": raw_sp, "changed": False})
                        continue
                    results.append({"action": "pending_unavailable_profile", "settings_path": raw_sp, "changed": False})
                    continue
                _require_plain_ancestors_and_leaf(copilot_home, allow_missing=False)
                if not copilot_home.is_dir():
                    raise UserSettingsRollbackError(f"Copilot home is not a directory: {copilot_home}")
                pre_fresh = _ledger_stat_tok() == ledger_tok
                if pre_fresh and not os.path.lexists(settings_path) and not bool(initial_entry.get("pending")):
                    act = _retire_absent_pending_delete(suite_root, ledger, key, settings_path, _remaining_timeout(deadline, lock_timeout)) if _can_retire_pending_delete(initial_entry) else "pending_unavailable_settings"
                    results.append({"action": act, "settings_path": raw_sp, "changed": False})
                    continue
                pre_existing: dict[str, Any] | None = None
                pre_existed = True
                if pre_fresh:
                    try:
                        _pre_p, pre_existing, pre_existed = _read_settings_bounded(settings_path)
                    except UserSettingsRollbackError as pre_exc:
                        if "identity changed during read" not in str(pre_exc):
                            raise
                if pre_fresh and not pre_existed and not bool(initial_entry.get("pending")):
                    act = _retire_absent_pending_delete(suite_root, ledger, key, settings_path, _remaining_timeout(deadline, lock_timeout)) if _can_retire_pending_delete(initial_entry) else "pending_unavailable_settings"
                    results.append({"action": act, "settings_path": raw_sp, "changed": False})
                    continue
                if pre_fresh and pre_existed and pre_existing is not None and not bool(initial_entry.get("pending")):
                    pre_noop = _rollback_noop_action(pre_existing, initial_entry, settings_path)
                    if pre_noop is not None:
                        if not _is_standing_legacy_footprint(suite_root):
                            results.append({"action": "skipped_standing_new_footprint", "settings_path": raw_sp, "changed": False})
                            continue
                        retired_entries[key] = (initial_entry, None)
                        results.append({"action": pre_noop, "settings_path": raw_sp, "changed": False})
                        continue
                    if bool(initial_entry.get("had_prior")) and (pre_missing := _missing_prior_directory(True, initial_entry.get("prior_value"))) is not None:
                        results.append(_missing_prior_result(raw_sp, pre_missing))
                        continue
                with _settings_mutation_lock(settings_path, timeout=_remaining_timeout(deadline, lock_timeout)):
                    if not _is_standing_legacy_footprint(suite_root):
                        results.append({"action": "skipped_standing_new_footprint", "settings_path": raw_sp, "changed": False})
                        continue
                    if _ledger_stat_tok() == ledger_tok:
                        entry: dict[str, Any] | None = cached_entries.get(key)
                    else:
                        with _file_mutation_lock(ledger, _LEDGER_THREAD_LOCK, timeout=_remaining_timeout(deadline, lock_timeout)):
                            if os.path.lexists(ledger):
                                cached_entries = _read_ledger_entries_unlocked(suite_root)
                                ledger_tok = _ledger_stat_tok()
                            else:
                                cached_entries, ledger_tok = {}, None
                            entry = cached_entries.get(key)
                    if entry is None:
                        results.append({"action": "unchanged", "settings_path": raw_sp, "changed": False})
                        continue
                    had_prior, prior_value = bool(entry.get("had_prior")), entry.get("prior_value")
                    prefix, existing, existed = _read_settings_bounded(settings_path)
                    if not existed:
                        if _can_retire_pending_delete(entry):
                            _fsync_directory(settings_path.parent)
                            act, repl = _pending_delete_outcome(entry, settings_path.parent)
                            retired_entries[key] = (entry, repl)
                            results.append({"action": act, "settings_path": raw_sp, "changed": False})
                            continue
                        if _can_settle_pending_uncreated(entry, settings_path.parent):
                            retired_entries[key] = (entry, None)
                            results.append({"action": "unchanged", "settings_path": raw_sp, "changed": False})
                            continue
                        results.append({"action": "pending_unavailable_settings", "settings_path": raw_sp, "changed": False})
                        continue
                    noop = _rollback_noop_action(existing, entry, settings_path)
                    if noop is not None:
                        retired_entries[key] = (entry, None)
                        results.append({"action": noop, "settings_path": raw_sp, "changed": False})
                        continue
                    raw_mps = existing["extraKnownMarketplaces"]
                    current = raw_mps.get(PROMOTED_MARKETPLACE_NAME)
                    updated, new_mps = dict(existing), dict(raw_mps)
                    if had_prior:
                        if (missing_dir := _missing_prior_directory(had_prior, prior_value)) is not None:
                            results.append(_missing_prior_result(raw_sp, missing_dir))
                            continue
                        new_mps[PROMOTED_MARKETPLACE_NAME] = prior_value
                        updated["extraKnownMarketplaces"] = new_mps
                    else:
                        new_mps.pop(PROMOTED_MARKETPLACE_NAME, None)
                        if new_mps or bool(entry.get("had_mps_key_before", True)):
                            updated["extraKnownMarketplaces"] = new_mps
                        else:
                            updated.pop("extraKnownMarketplaces", None)
                    will_remove = not had_prior and not bool(entry.get("existed_before", True)) and not updated and not prefix
                    undo_rec: dict[str, Any] = {
                        "key": key, "settings_path": raw_sp, "entry": copy.deepcopy(entry),
                        "written_had_prior": had_prior, "written_value": copy.deepcopy(prior_value) if had_prior else None,
                        "stamped_value": copy.deepcopy(current), "removed_file": will_remove,
                    }
                    if migration_id is not None: undo_rec["migration_id"] = migration_id
                    if persist_undo:
                        from ._promoted_user_settings_rollback_undo import persist_rollback_undo_record
                        persist_rollback_undo_record(suite_root, key, undo_rec, lock_timeout=_remaining_timeout(deadline, lock_timeout))
                    settled_entry = entry
                    if will_remove:
                        settled_entry = {**entry, "pending_delete": True}
                        with _file_mutation_lock(ledger, _LEDGER_THREAD_LOCK, timeout=_remaining_timeout(deadline, lock_timeout)):
                            live_entries = _read_ledger_entries_unlocked(suite_root)
                            if key in live_entries and _same_json_value(live_entries[key], entry):
                                live_entries[key] = settled_entry
                                _write_ledger_entries_unlocked(suite_root, live_entries)
                            cached_entries, ledger_tok = live_entries, _ledger_stat_tok()
                        settings_path.unlink(missing_ok=True)
                        _fsync_directory(settings_path.parent)
                    else:
                        _write_settings_atomic(settings_path, prefix, updated)
                    if undo_records is not None:
                        undo_records.append(undo_rec)
                    retired_entries[key] = (settled_entry, None)
                    results.append({"action": "restored_prior" if had_prior else "retired", "settings_path": raw_sp, "changed": True})
            except (UserSettingsRollbackError, OSError, RecursionError) as exc:
                if deadline is not None and "Timed out waiting for" in str(exc):
                    results.append({"action": "pending_lock_budget_exhausted", "settings_path": raw_sp, "changed": False})
                else:
                    errors.append({"settings_path": raw_sp, "error": str(exc)})
    finally:
        if retired_entries:
            try:
                _remove_ledger_entry(suite_root, retired_entries, lock_timeout=_remaining_timeout(deadline, lock_timeout))
            except (UserSettingsRollbackError, OSError, RecursionError) as exc:
                errors.append({"settings_path": str(ledger), "error": str(exc)})

    skipped_new = sum(1 for item in results if item.get("action") == "skipped_standing_new_footprint")
    pending_unavailable = sum(1 for item in results if item.get("action") in _pending_actions())
    if errors or pending_unavailable:
        status = "partial"
    elif skipped_new and skipped_new == len(results):
        status = "skipped_standing_new_footprint"
    elif skipped_new:
        status = "partial"
    else:
        status = "ok"
    return {"status": status, "results": results, "errors": errors}


def restore_user_marketplace_for_migration_rollback(
    home: Path, *, timeout: float = 15.0,
    undo_records: list[dict[str, Any]] | None = None, migration_id: str | None = None,
) -> dict[str, Any] | None:
    """Restore recorded user-global marketplace entries under an active rollback's maintenance."""
    if not os.path.lexists(user_ledger_path(home / ".copilot-extensions")):
        return None
    dl = time.monotonic() + max(0.0, timeout)
    try:
        return rollback_user_global_marketplace_from_ledger(
            home, lock_timeout=min(5.0, max(0.0, timeout)), deadline=dl, undo_records=undo_records, persist_undo=True, migration_id=migration_id,
        )
    except (UserSettingsRollbackError, OSError) as exc:
        return {"status": "error", "results": [], "errors": [{"error": str(exc)}]}


from ._promoted_user_settings_rollback_undo import (  # noqa: E402
    clear_rollback_undo as clear_rollback_undo,
    preview_user_global_marketplace_rollback as preview_user_global_marketplace_rollback,
    reapply_user_marketplace_after_failed_rollback as reapply_user_marketplace_after_failed_rollback,
    rollback_undo_path as rollback_undo_path,
)


def rollback_user_global_marketplace_serialized(
    home: Path, *, owner_session: str | None = None, lock_timeout: float = 5.0,
) -> dict[str, Any]:
    """Run user-global rollback serialized against ``footprint migrate`` maintenance."""
    from .footprint_migration import Maintenance

    suite_root = home / ".copilot-extensions"
    if not os.path.lexists(user_ledger_path(suite_root)):
        return {"status": "unchanged", "results": [], "errors": []}
    if not _is_standing_legacy_footprint(suite_root):
        return {"status": "skipped_standing_new_footprint", "results": [], "errors": []}
    session = owner_session or os.environ.get("COPILOT_AGENT_SESSION_ID") or f"restore-user-marketplace-{os.getpid()}"
    maint = Maintenance(home, session, "restore pending user-global marketplace settings")
    try:
        try:
            maint.enter(60)
        except Exception as exc:  # noqa: BLE001 - distinguish acquisition refusal from post-token setup failure
            st = "maintenance_active" if maint.token is None else "error"
            msg = f"migration maintenance active: {exc}" if maint.token is None else f"migration maintenance setup failed: {exc}"
            return {"status": st, "results": [], "errors": [{"error": msg}]}
        return rollback_user_global_marketplace_from_ledger(home, lock_timeout=lock_timeout)
    finally:
        if maint.token is not None:
            maint.release()
