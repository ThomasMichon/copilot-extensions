"""Dependency-free subsystem and incremental-behavior GUID KillSwitch table."""

from __future__ import annotations

import errno
import getpass
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

MAX_TABLE_BYTES = 64 * 1024
CONTRACT: dict[str, object] = {
    "id": "copilot-extensions.killswitch-table",
    "version": 1,
}
GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_ALL_TOKENS = frozenset({"*", "all"})
_BREAKGLASS_SUBSYSTEMS = frozenset({"hooks.pre_tool", "hooks.anchor_guard"})
_ENTRY_META_FIELDS = frozenset({"tripped", "enabled", "reason", "set_by", "set_at"})
_LEGACY_SWITCH_SPECS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("pretool-killswitch.json", ("hooks.anchor_guard", "hooks.pre_tool")),
    ("bootstrap-killswitch.json", ("updates.auto", "updates.bootstrap")),
)

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[int, int, KillswitchSnapshot]] = {}
_WARNED_BAD_FILES: set[tuple[str, int]] = set()
_MUTATION_THREAD_LOCK = threading.Lock()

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


@dataclass(frozen=True)
class KillswitchSnapshot:
    """Immutable view of the parsed on-disk killswitch table."""

    tripped_guids: dict[str, dict[str, str]]
    subsystems: dict[str, dict[str, str]]
    error: str | None = None


def normalize_key(key: str) -> str:
    cleaned = key.strip()
    if not cleaned or not KEY_RE.match(cleaned):
        raise ValueError(f"invalid killswitch key: {key!r}")
    return cleaned.lower()


def is_guid(key: str) -> bool:
    return GUID_RE.match(key.strip()) is not None


def table_path(*, environ: Mapping[str, str] | None = None) -> Path:
    env = os.environ if environ is None else environ
    override = env.get("CE_KILLSWITCH_TABLE_FILE", "").strip()
    if override:
        resolved = Path(override).expanduser()
        if not resolved.is_absolute():
            raise ValueError("CE_KILLSWITCH_TABLE_FILE must be an absolute path")
        return resolved
    durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
        if not base.is_absolute():
            raise ValueError("COPILOT_EXTENSIONS_DURABLE_HOME must be an absolute path")
    else:
        base = Path.home() / ".copilot-extensions"
    yaml_candidate = base / "killswitches.yaml"
    json_candidate = base / "killSwitches" / "killswitch-table.json"
    if json_candidate.exists() and not yaml_candidate.exists():
        return json_candidate
    return yaml_candidate


def breakglass_active(*, environ: Mapping[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    return env.get("CE_BREAKGLASS", "").strip().lower() in _TRUTHY


def env_tripped_keys(*, environ: Mapping[str, str] | None = None) -> frozenset[str]:
    env = os.environ if environ is None else environ
    raw = env.get("CE_KILLSWITCH", "").strip()
    if not raw:
        return frozenset()
    tokens = {part.strip().lower() for part in re.split(r"[,;\s]+", raw) if part.strip()}
    return frozenset(tokens)


def _parse_entry_meta(raw: object) -> dict[str, str] | None:
    if isinstance(raw, bool):
        return {} if raw else None
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"off", "tripped", "disabled", "paused"}:
            return {}
        if lowered in {"on", "enabled", "active", "normal"}:
            return None
        return {"reason": raw.strip()}
    if isinstance(raw, dict):
        if "tripped" in raw and raw["tripped"] is False:
            return None
        if "enabled" in raw and raw["enabled"] is True:
            return None
        meta: dict[str, str] = {}
        for field in ("reason", "set_by", "set_at"):
            val = raw.get(field)
            if isinstance(val, str) and val:
                meta[field] = val
        return meta
    return None


def _strip_yaml_comment(raw_line: str) -> str:
    quote: str | None = None
    for idx, ch in enumerate(raw_line):
        if quote is not None:
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
        elif ch == "#" and (idx == 0 or raw_line[idx - 1].isspace()):
            return raw_line[:idx].rstrip()
    return raw_line.rstrip()


def _split_flow_items(inner: str) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in inner:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in {'"', "'"}:
            quote = ch
            buf.append(ch)
        elif ch in {"{", "["}:
            depth += 1
            buf.append(ch)
        elif ch in {"}", "]"}:
            depth -= 1
            if depth < 0:
                raise ValueError("unbalanced closing bracket in YAML flow collection")
            buf.append(ch)
        elif ch == "," and depth == 0:
            items.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if quote is not None or depth != 0:
        raise ValueError("unterminated quote or nested YAML flow collection")
    if buf:
        items.append("".join(buf))
    return items


def _parse_yaml_scalar(raw_val: str) -> object:
    val = raw_val.strip()
    if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
        return val[1:-1]
    lowered = val.lower()
    if lowered in {"true", "yes", "on"}:
        return True
    if lowered in {"false", "no", "off"}:
        return False
    if lowered in {"null", "~"}:
        return None
    if val.isdigit():
        return int(val)
    return val


def _parse_yaml_value(raw_val: str) -> object:
    flow = _parse_inline_flow(raw_val)
    return flow if flow is not None else _parse_yaml_scalar(raw_val)


def _parse_inline_flow(raw_val: str) -> object | None:
    val = raw_val.strip()
    if val.startswith("{"):
        if not val.endswith("}"):
            raise ValueError(f"unterminated YAML flow mapping: {val}")
        inner = val[1:-1].strip()
        out: dict[str, object] = {}
        if not inner:
            return out
        for pair in _split_flow_items(inner):
            if ":" not in pair:
                raise ValueError(f"invalid YAML flow mapping entry: {pair}")
            ik, iv = pair.split(":", 1)
            out[ik.strip().strip("\"'")] = _parse_yaml_value(iv)
        return out
    if val.startswith("["):
        if not val.endswith("]"):
            raise ValueError(f"unterminated YAML flow sequence: {val}")
        inner = val[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_value(item) for item in _split_flow_items(inner) if item.strip()]
    return None


def _parse_minimal_yaml(text: str) -> dict[str, object]:
    """Dependency-free indentation-stack YAML subset parser when PyYAML is absent."""
    root: dict[str, object] = {}
    stack: list[
        tuple[int, dict[str, object] | list[object], tuple[dict[str, object], str] | None]
    ] = [(-1, root, None)]
    for raw_line in text.splitlines():
        line = _strip_yaml_comment(raw_line)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        is_seq_item = stripped.startswith("- ") or stripped == "-"
        if is_seq_item:
            while len(stack) > 1 and (
                stack[-1][0] > indent or (stack[-1][0] == indent and stack[-1][2] is None)
            ):
                stack.pop()
        else:
            while len(stack) > 1 and stack[-1][0] >= indent:
                stack.pop()
        _, container, parent_ref = stack[-1]
        if is_seq_item:
            item_raw = stripped[2:].strip() if stripped.startswith("- ") else ""
            if isinstance(container, dict):
                if container or parent_ref is None:
                    raise ValueError("unexpected YAML sequence item inside non-empty mapping")
                p_dict, p_key = parent_ref
                seq: list[object] = []
                p_dict[p_key] = seq
                stack[-1] = (stack[-1][0], seq, parent_ref)
                container = seq
            container.append(_parse_yaml_value(item_raw) if item_raw else None)
            continue
        if ":" not in stripped or not isinstance(container, dict):
            raise ValueError(f"unsupported YAML line: {stripped}")
        raw_k, raw_v = stripped.split(":", 1)
        clean_k = raw_k.strip().strip("\"'")
        val_str = raw_v.strip()
        if not val_str:
            child: dict[str, object] = {}
            container[clean_k] = child
            stack.append((indent, child, (container, clean_k)))
        else:
            container[clean_k] = _parse_yaml_value(val_str)
    return root


def _decode_table_text(text: str) -> object:
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        return json.loads(text)
    try:
        import yaml  # type: ignore[import-untyped]

        loaded: object = yaml.safe_load(text)
        return {} if loaded is None else loaded
    except ImportError:
        if ":" not in text and text.strip():
            raise ValueError("invalid killswitch configuration syntax") from None
        return _parse_minimal_yaml(text)
    except Exception as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc


def _flatten_subsystem_entries(
    mapping: Mapping[object, object], prefix: str = ""
) -> list[tuple[str, object]]:
    flattened: list[tuple[str, object]] = []
    for raw_k, raw_v in mapping.items():
        if not isinstance(raw_k, str) or not raw_k.strip():
            continue
        full_k = f"{prefix}.{raw_k.strip()}" if prefix else raw_k.strip()
        if isinstance(raw_v, dict) and raw_v and not (set(raw_v.keys()) & _ENTRY_META_FIELDS):
            flattened.extend(_flatten_subsystem_entries(raw_v, full_k))
        else:
            flattened.append((full_k, raw_v))
    return flattened


def _parse_raw_table(data: object) -> KillswitchSnapshot:
    if not isinstance(data, dict):
        raise ValueError("killswitch table must be a mapping")
    if "contract" in data:
        contract = data["contract"]
        if (
            not isinstance(contract, dict)
            or contract.get("id") != CONTRACT["id"]
            or contract.get("version") != 1
        ):
            raise ValueError("unsupported killswitch-table contract")

    guids: dict[str, dict[str, str]] = {}
    raw_guids = data.get("tripped_guids", {})
    if isinstance(raw_guids, list):
        for item in raw_guids:
            if isinstance(item, str) and is_guid(item):
                guids[item.strip().lower()] = {}
    elif isinstance(raw_guids, dict):
        for k, v in raw_guids.items():
            if isinstance(k, str) and is_guid(k):
                meta = _parse_entry_meta(v)
                if meta is not None:
                    guids[k.strip().lower()] = meta
    elif raw_guids is not None:
        raise ValueError("tripped_guids must be an object or array")

    subsystems: dict[str, dict[str, str]] = {}
    raw_subs = data.get("subsystems", {})
    if isinstance(raw_subs, list):
        for item in raw_subs:
            if isinstance(item, str) and KEY_RE.match(item.strip()):
                subsystems[item.strip().lower()] = {}
    elif isinstance(raw_subs, dict):
        for k, v in _flatten_subsystem_entries(raw_subs):
            if not KEY_RE.match(k):
                continue
            # For subsystems, bare boolean `false` / `"off"` means disabled (tripped),
            # while `{"tripped": true}` also means tripped.
            if v is False:
                subsystems[k.lower()] = {}
            elif v is True:
                continue
            else:
                meta = _parse_entry_meta(v)
                if meta is not None:
                    subsystems[k.lower()] = meta
    elif raw_subs is not None:
        raise ValueError("subsystems must be an object or array")

    return KillswitchSnapshot(tripped_guids=guids, subsystems=subsystems)


def read_table(
    path: Path | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> KillswitchSnapshot:
    try:
        resolved = table_path(environ=environ) if path is None else path
    except ValueError as exc:
        return KillswitchSnapshot({}, {}, error=str(exc))

    key = str(resolved)
    try:
        st = resolved.stat()
    except FileNotFoundError:
        with _CACHE_LOCK:
            _CACHE.pop(key, None)
        return KillswitchSnapshot({}, {})
    except OSError as exc:
        return KillswitchSnapshot({}, {}, error=str(exc))

    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None and cached[0] == st.st_mtime_ns and cached[1] == st.st_size:
            return cached[2]

    try:
        with resolved.open("rb") as stream:
            raw = stream.read(MAX_TABLE_BYTES + 1)
        if len(raw) > MAX_TABLE_BYTES:
            raise ValueError("killswitch table exceeds 64 KiB")
        parsed = _decode_table_text(raw.decode("utf-8-sig"))
        snap = _parse_raw_table(parsed)
    except (OSError, UnicodeError, ValueError) as exc:
        err = str(exc)
        err_snap = KillswitchSnapshot({}, {}, error=err)
        warn_key = (key, st.st_mtime_ns)
        with _CACHE_LOCK:
            _CACHE[key] = (st.st_mtime_ns, st.st_size, err_snap)
            if warn_key not in _WARNED_BAD_FILES:
                _WARNED_BAD_FILES.add(warn_key)
                print(
                    f"[killswitch] ignoring invalid state at {resolved}: {err}",
                    file=sys.stderr,
                )
        return err_snap

    with _CACHE_LOCK:
        _CACHE[key] = (st.st_mtime_ns, st.st_size, snap)
    return snap


def _matches_subsystem_hierarchy(
    norm: str, active_keys: Mapping[str, Any] | frozenset[str]
) -> bool:
    if norm in active_keys:
        return True
    if is_guid(norm):
        return False
    parts = norm.split(".")
    for idx in range(1, len(parts)):
        if ".".join(parts[:idx]) in active_keys:
            return True
    return False


def _legacy_search_dirs(table_file: Path) -> tuple[Path, ...]:
    base = table_file.parent
    durable_root = base.parent if base.name == "killSwitches" else base
    return (durable_root / "killSwitches", durable_root)


def _active_legacy_switches(table_file: Path) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    dirs = _legacy_search_dirs(table_file)
    for filename, affected in _LEGACY_SWITCH_SPECS:
        for folder in dirs:
            candidate = folder / filename
            try:
                if not candidate.is_file():
                    continue
                raw = candidate.read_bytes()
                if len(raw) <= 16 * 1024:
                    obj = json.loads(raw.decode("utf-8-sig"))
                    if isinstance(obj, dict) and obj.get("active") is True:
                        reason = obj.get("reason", "")
                        found.append(
                            {
                                "file": str(candidate),
                                "subsystems": list(affected),
                                "reason": reason if isinstance(reason, str) else "",
                                "reset_hint": (
                                    f'Set "active": false in or remove {candidate} '
                                    "('killswitch reset' only edits the main table)"
                                ),
                            }
                        )
                # Primary file under killSwitches/ is authoritative whenever it exists,
                # even when inactive (`"active": false`), so do not fall through to root.
                break
            except (OSError, UnicodeError, ValueError):
                break
    return found


def tripped(
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> bool:
    """Return True if ``key`` (a behavior GUID or subsystem name) is tripped."""
    norm = normalize_key(key)
    env_keys = env_tripped_keys(environ=environ)
    if (env_keys & _ALL_TOKENS) or _matches_subsystem_hierarchy(norm, env_keys):
        return True
    if norm in _BREAKGLASS_SUBSYSTEMS and breakglass_active(environ=environ):
        return True

    resolved_path: Path | None = path
    if resolved_path is None:
        try:
            resolved_path = table_path(environ=environ)
        except ValueError:
            return False

    snap = read_table(resolved_path, environ=environ)
    if is_guid(norm):
        return norm in snap.tripped_guids
    if _matches_subsystem_hierarchy(norm, snap.subsystems):
        return True

    # Bridge pre-existing companion switch files in the same durable home / killSwitches/ folder.
    for leg in _active_legacy_switches(resolved_path):
        leg_subs = leg.get("subsystems", [])
        if isinstance(leg_subs, list) and _matches_subsystem_hierarchy(
            norm, frozenset(str(s) for s in leg_subs)
        ):
            return True
    return False


def _shared_lock_file(path: Path) -> Path:
    if path.name == "killswitch-table.json" and path.parent.name == "killSwitches":
        return path.parent.parent / "killswitches.yaml.lock"
    if path.name == "killswitches.yaml":
        return path.parent / "killswitches.yaml.lock"
    return path.with_name(path.name + ".lock")


@contextmanager
def _table_lock(path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    deadline = time.monotonic() + timeout
    if not _MUTATION_THREAD_LOCK.acquire(timeout=timeout):
        raise TimeoutError("killswitch table lock unavailable")
    try:
        lock_file = _shared_lock_file(path)
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink() or lock_file.is_symlink():
            raise OSError("killswitch table or lock file must not be a symlink")
        with lock_file.open("a+b") as stream:
            while True:
                try:
                    _lock_byte(stream)
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                        raise
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("killswitch table lock unavailable") from exc
                    time.sleep(min(0.025, remaining))
            try:
                yield
            finally:
                _unlock_byte(stream)
    finally:
        _MUTATION_THREAD_LOCK.release()


def _fallback_json_candidates(path: Path) -> list[Path]:
    if path.name == "killswitches.yaml":
        return [path.parent / "killSwitches" / "killswitch-table.json"]
    return []


def _retire_superseded_fallbacks(path: Path) -> bool:
    any_removed = False
    for fb in _fallback_json_candidates(path):
        try:
            if fb.exists():
                fb.unlink(missing_ok=True)
                any_removed = True
        except OSError:
            pass
        with _CACHE_LOCK:
            _CACHE.pop(str(fb), None)
    return any_removed


def _write_snapshot_unlocked(path: Path, snap: KillswitchSnapshot) -> None:
    _retire_superseded_fallbacks(path)
    fallback_still_present = any(fb.exists() for fb in _fallback_json_candidates(path))
    if not snap.tripped_guids and not snap.subsystems and not fallback_still_present:
        path.unlink(missing_ok=True)
        with _CACHE_LOCK:
            _CACHE.pop(str(path), None)
        return
    payload: dict[str, object] = {
        "contract": CONTRACT,
        "subsystems": {k: {"tripped": True, **v} for k, v in sorted(snap.subsystems.items())},
        "tripped_guids": dict(sorted(snap.tripped_guids.items())),
    }
    encoded = (json.dumps(payload, indent=2) + "\n").encode("utf-8")
    if len(encoded) > MAX_TABLE_BYTES:
        raise ValueError("killswitch update exceeds 64 KiB table limit")
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".tmp.", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)
    with _CACHE_LOCK:
        _CACHE.pop(str(path), None)


def trip(
    key: str,
    *,
    reason: str = "",
    set_by: str | None = None,
    dry_run: bool = False,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object]:
    norm = normalize_key(key)
    initial = table_path(environ=environ) if path is None else path
    actor = set_by or f"{getpass.getuser()}@{socket.gethostname()}"
    now_iso = datetime.now(timezone.utc).isoformat()
    meta: dict[str, str] = {"set_by": actor, "set_at": now_iso}
    if reason.strip():
        meta["reason"] = reason.strip()
    kind = "guid" if is_guid(norm) else "subsystem"

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "trip",
            "key": norm,
            "kind": kind,
            "path": str(initial),
            "entry": meta,
        }

    with _table_lock(initial):
        resolved = table_path(environ=environ) if path is None else initial
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if resolved.is_symlink():
            raise OSError("killswitch table must not be a symlink")
        current = read_table(resolved, environ=environ)
        if current.error is not None:
            raise ValueError(
                f"refusing to overwrite unreadable or unsupported killswitch table at {resolved}: "
                f"{current.error} (use 'reset --all' to replace it)"
            )
        guids = dict(current.tripped_guids)
        subs = dict(current.subsystems)
        if kind == "guid":
            guids[norm] = meta
        else:
            subs[norm] = meta
        _write_snapshot_unlocked(resolved, KillswitchSnapshot(guids, subs))

    return {
        "ok": True,
        "dry_run": False,
        "action": "trip",
        "key": norm,
        "kind": kind,
        "path": str(resolved),
        "entry": meta,
    }


def reset(
    key: str | None = None,
    *,
    clear_all: bool = False,
    dry_run: bool = False,
    path: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, object]:
    if clear_all and key is not None:
        raise ValueError("pass either a key or --all, not both")
    if not clear_all and key is None:
        raise ValueError("specify a key to reset or pass --all")
    norm = normalize_key(key) if key is not None else None
    initial = table_path(environ=environ) if path is None else path

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "reset",
            "target": "all" if clear_all else norm,
            "path": str(initial),
        }

    removed = False
    with _table_lock(initial):
        resolved = table_path(environ=environ) if path is None else initial
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if resolved.is_symlink():
            raise OSError("killswitch table must not be a symlink")
        had_fallback = any(fb.exists() for fb in _fallback_json_candidates(resolved))
        if clear_all:
            removed = resolved.exists() or had_fallback
            _write_snapshot_unlocked(resolved, KillswitchSnapshot({}, {}))
        else:
            assert norm is not None
            current = read_table(resolved, environ=environ)
            if current.error is not None:
                raise ValueError(
                    f"refusing keyed reset on unreadable or unsupported killswitch table at "
                    f"{resolved}: {current.error} (use 'reset --all' to clear it)"
                )
            guids = dict(current.tripped_guids)
            subs = dict(current.subsystems)
            if norm in guids:
                del guids[norm]
                removed = True
            if norm in subs:
                del subs[norm]
                removed = True
            _write_snapshot_unlocked(resolved, KillswitchSnapshot(guids, subs))

    return {
        "ok": True,
        "dry_run": False,
        "action": "reset",
        "target": "all" if clear_all else norm,
        "removed": removed,
        "path": str(resolved),
    }


def load_registry(registry_path: Path | None = None) -> list[dict[str, object]]:
    if registry_path is None or not registry_path.is_file():
        return []
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("guids"), list):
        return []
    today = datetime.now(timezone.utc).date()
    entries: list[dict[str, object]] = []
    for item in raw["guids"]:
        if not isinstance(item, dict) or not isinstance(item.get("guid"), str):
            continue
        entry = dict(item)
        intro = item.get("introduced_on")
        bake = item.get("bake_days")
        if isinstance(intro, str) and isinstance(bake, int):
            try:
                age_days = (today - date.fromisoformat(intro)).days
                entry["age_days"] = age_days
                entry["baked"] = age_days >= bake
            except ValueError:
                pass
        entries.append(entry)
    return entries


def status(
    *,
    environ: Mapping[str, str] | None = None,
    path: Path | None = None,
    registry_path: Path | None = None,
) -> dict[str, object]:
    resolved = table_path(environ=environ) if path is None else path
    snap = read_table(resolved, environ=environ)
    env_keys = env_tripped_keys(environ=environ)
    bg = breakglass_active(environ=environ)
    legacy_switches = _active_legacy_switches(resolved)

    merged_subs: dict[str, dict[str, str]] = {k: dict(v) for k, v in snap.subsystems.items()}
    effective_subs: dict[str, dict[str, object]] = {
        k: {
            "tripped": True,
            "source": "table",
            "path": str(resolved),
            "reset_hint": f"worktree-manager killswitch reset {k}",
            **v,
        }
        for k, v in snap.subsystems.items()
    }
    if bg:
        for bkey in sorted(_BREAKGLASS_SUBSYSTEMS):
            effective_subs.setdefault(
                bkey,
                {
                    "tripped": True,
                    "source": "env:CE_BREAKGLASS",
                    "reset_hint": "Unset CE_BREAKGLASS",
                },
            )
    for ekey in sorted(env_keys):
        if not is_guid(ekey):
            effective_subs.setdefault(
                ekey,
                {
                    "tripped": True,
                    "source": "env:CE_KILLSWITCH",
                    "reset_hint": "Unset or edit CE_KILLSWITCH",
                },
            )
    for leg in legacy_switches:
        leg_file = str(leg.get("file", ""))
        leg_hint = str(leg.get("reset_hint", ""))
        leg_reason = str(leg.get("reason", ""))
        leg_subs = leg.get("subsystems", [])
        if not isinstance(leg_subs, list):
            continue
        for skey in leg_subs:
            sname = str(skey)
            meta_entry: dict[str, str] = {
                "source": "legacy_file",
                "path": leg_file,
                "reset_hint": leg_hint,
            }
            if leg_reason:
                meta_entry["reason"] = leg_reason
            merged_subs.setdefault(sname, meta_entry)
            effective_subs.setdefault(
                sname,
                {"tripped": True, **meta_entry},
            )

    reg = load_registry(registry_path)
    for entry in reg:
        guid = str(entry.get("guid", "")).lower()
        entry["tripped"] = tripped(guid, environ=environ, path=resolved) if guid else False
    return {
        "contract": CONTRACT,
        "ok": snap.error is None,
        "path": str(resolved),
        "breakglass": bg,
        "env_killswitches": sorted(env_keys),
        "subsystems": merged_subs,
        "effective_subsystems": effective_subs,
        "legacy_switches": legacy_switches,
        "tripped_guids": snap.tripped_guids,
        "registered_guids": reg,
        **({"error": snap.error} if snap.error else {}),
    }


from ._cli import build_parser, run_cli  # noqa: E402

__all__ = [
    "CONTRACT",
    "MAX_TABLE_BYTES",
    "KillswitchSnapshot",
    "breakglass_active",
    "build_parser",
    "env_tripped_keys",
    "is_guid",
    "load_registry",
    "normalize_key",
    "read_table",
    "reset",
    "run_cli",
    "status",
    "table_path",
    "trip",
    "tripped",
]
