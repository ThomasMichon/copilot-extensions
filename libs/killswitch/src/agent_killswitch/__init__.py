"""Dependency-free subsystem and incremental-behavior GUID KillSwitch table."""

from __future__ import annotations

import argparse
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
import errno
import getpass
import json
import os
from pathlib import Path
import re
import socket
import sys
import tempfile
import threading
import time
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

_CACHE_LOCK = threading.Lock()
_CACHE: dict[str, tuple[int, int, "KillswitchSnapshot"]] = {}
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
    tokens = {
        part.strip().lower()
        for part in re.split(r"[,;\s]+", raw)
        if part.strip()
    }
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


def _parse_minimal_yaml(text: str) -> dict[str, object]:
    """Dependency-free parser for simple `killswitches.yaml` files when PyYAML is absent."""
    result: dict[str, object] = {}
    section: str | None = None
    sub_prefix: str | None = None
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0 and ":" in stripped:
            key, val = [p.strip() for p in stripped.split(":", 1)]
            sub_prefix = None
            if not val:
                section = key
                result.setdefault(key, [] if key == "tripped_guids" else {})
            else:
                section = None
                result[key] = int(val) if val.isdigit() else val.strip("\"'")
        elif section == "tripped_guids" and stripped.startswith("- "):
            item = stripped[2:].strip().strip("\"'")
            lst = result.setdefault("tripped_guids", [])
            if isinstance(lst, list):
                lst.append(item)
        elif section == "subsystems" and ":" in stripped:
            k, v = [p.strip() for p in stripped.split(":", 1)]
            subs = result.setdefault("subsystems", {})
            if not isinstance(subs, dict):
                continue
            if not v:
                sub_prefix = k
            else:
                full_key = f"{sub_prefix}.{k}" if indent >= 4 and sub_prefix else k
                if indent <= 2:
                    sub_prefix = None
                subs[full_key] = v.strip("\"'")
    return result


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
            raise ValueError("invalid killswitch configuration syntax")
        return _parse_minimal_yaml(text)
    except Exception as exc:
        raise ValueError(f"invalid YAML: {exc}") from exc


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
        for k, v in raw_subs.items():
            if not isinstance(k, str) or not KEY_RE.match(k.strip()):
                continue
            # For subsystems, bare boolean `false` / `"off"` means disabled (tripped),
            # while `{"tripped": true}` also means tripped.
            if v is False:
                subsystems[k.strip().lower()] = {}
            elif v is True:
                continue
            else:
                meta = _parse_entry_meta(v)
                if meta is not None:
                    subsystems[k.strip().lower()] = meta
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
        warn_key = (key, st.st_mtime_ns)
        with _CACHE_LOCK:
            if warn_key not in _WARNED_BAD_FILES:
                _WARNED_BAD_FILES.add(warn_key)
                print(
                    f"[killswitch] ignoring invalid state at {resolved}: {err}",
                    file=sys.stderr,
                )
        return KillswitchSnapshot({}, {}, error=err)

    with _CACHE_LOCK:
        _CACHE[key] = (st.st_mtime_ns, st.st_size, snap)
    return snap


def _legacy_sibling_active(base_dir: Path, filename: str) -> bool:
    for folder in (base_dir, base_dir / "killSwitches"):
        candidate = folder / filename
        try:
            if not candidate.is_file():
                continue
            raw = candidate.read_bytes()
            if len(raw) > 16 * 1024:
                continue
            obj = json.loads(raw.decode("utf-8-sig"))
            if isinstance(obj, dict) and obj.get("active") is True:
                return True
        except (OSError, UnicodeError, ValueError):
            continue
    return False


def tripped(
    key: str,
    *,
    environ: Mapping[str, str] | None = None,
    path: Path | None = None,
) -> bool:
    """Return True if ``key`` (a behavior GUID or subsystem name) is tripped."""
    norm = normalize_key(key)
    env_keys = env_tripped_keys(environ=environ)
    if env_keys & _ALL_TOKENS or norm in env_keys:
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
    if norm in snap.subsystems:
        return True
    # Parent-prefix match for hierarchical subsystems (e.g. tripping `dispatch.roles`
    # also trips `dispatch.roles.reviewer`).
    parts = norm.split(".")
    for idx in range(1, len(parts)):
        if ".".join(parts[:idx]) in snap.subsystems:
            return True

    # Bridge pre-existing companion switch files in the same killSwitches/ folder.
    if norm in _BREAKGLASS_SUBSYSTEMS and _legacy_sibling_active(
        resolved_path.parent, "pretool-killswitch.json"
    ):
        return True
    if norm in {"updates.bootstrap", "updates.auto"} and _legacy_sibling_active(
        resolved_path.parent, "bootstrap-killswitch.json"
    ):
        return True
    return False


@contextmanager
def _table_lock(path: Path, *, timeout: float = 5.0) -> Iterator[None]:
    deadline = time.monotonic() + timeout
    if not _MUTATION_THREAD_LOCK.acquire(timeout=timeout):
        raise TimeoutError("killswitch table lock unavailable")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = path.with_name(path.name + ".lock")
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


def _write_snapshot_unlocked(path: Path, snap: KillswitchSnapshot) -> None:
    if not snap.tripped_guids and not snap.subsystems:
        path.unlink(missing_ok=True)
        with _CACHE_LOCK:
            _CACHE.pop(str(path), None)
        return
    payload: dict[str, object] = {
        "contract": CONTRACT,
        "subsystems": {
            k: {"tripped": True, **v} for k, v in sorted(snap.subsystems.items())
        },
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
    resolved = table_path(environ=environ) if path is None else path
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
            "path": str(resolved),
            "entry": meta,
        }

    with _table_lock(resolved):
        current = read_table(resolved, environ=environ)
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
    resolved = table_path(environ=environ) if path is None else path

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "action": "reset",
            "target": "all" if clear_all else norm,
            "path": str(resolved),
        }

    removed = False
    with _table_lock(resolved):
        if clear_all:
            removed = resolved.exists()
            _write_snapshot_unlocked(resolved, KillswitchSnapshot({}, {}))
        else:
            assert norm is not None
            current = read_table(resolved, environ=environ)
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
    reg = load_registry(registry_path)
    for entry in reg:
        guid = str(entry.get("guid", "")).lower()
        entry["tripped"] = tripped(guid, environ=environ, path=resolved) if guid else False
    return {
        "contract": CONTRACT,
        "ok": snap.error is None,
        "path": str(resolved),
        "breakglass": breakglass_active(environ=environ),
        "env_killswitches": sorted(env_tripped_keys(environ=environ)),
        "subsystems": snap.subsystems,
        "tripped_guids": snap.tripped_guids,
        "registered_guids": reg,
        **({"error": snap.error} if snap.error else {}),
    }


def build_parser(prog: str = "worktree-manager killswitch") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description="Inspect, trip, or reset subsystem and incremental-behavior GUID KillSwitches.",
    )
    sub = parser.add_subparsers(dest="killswitch_verb", required=True)

    p_status = sub.add_parser("status", help="[READ] Show active subsystem and GUID KillSwitches")
    p_status.add_argument("--json", action="store_true")

    p_check = sub.add_parser("check", help="[READ] Exit 0 if key/GUID is tripped, 1 if normal")
    p_check.add_argument("key", help="Subsystem name (e.g. hooks.pre_tool) or UUID4 behavior GUID")
    p_check.add_argument("--json", action="store_true")

    p_guids = sub.add_parser("guids", help="[READ] List registered behavior GUIDs and bake status")
    p_guids.add_argument("--registry", type=Path, default=None)
    p_guids.add_argument("--json", action="store_true")

    p_trip = sub.add_parser("trip", help="[MUTATE] Trip a subsystem or behavior GUID immediately")
    p_trip.add_argument("key", help="Subsystem name or UUID4 behavior GUID")
    p_trip.add_argument("--reason", default="", help="Diagnostic or incident reason")
    p_trip.add_argument("-n", "--dry-run", action="store_true", help="Preview mutation without writing")
    p_trip.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="[MUTATE] Reset one KillSwitch key or --all")
    p_reset.add_argument("key", nargs="?", default=None, help="Subsystem name or UUID4 behavior GUID")
    p_reset.add_argument("--all", dest="clear_all", action="store_true", help="Clear all on-disk KillSwitches")
    p_reset.add_argument("-n", "--dry-run", action="store_true", help="Preview reset without writing")
    p_reset.add_argument("--json", action="store_true")

    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    prog: str = "worktree-manager killswitch",
    registry_path: Path | None = None,
) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args or raw_args[0] in {"/?", "help"}:
        build_parser(prog=prog).print_help()
        return 0
    parser = build_parser(prog=prog)
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    verb: str = args.killswitch_verb
    try:
        if verb == "status":
            info = status(registry_path=registry_path)
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                _print_human_status(info)
            return 0 if info["ok"] else 2
        if verb == "check":
            active = tripped(args.key)
            if args.json:
                print(json.dumps({"key": normalize_key(args.key), "tripped": active}))
            return 0 if active else 1
        if verb == "guids":
            reg_file = args.registry or registry_path
            entries = load_registry(reg_file)
            for item in entries:
                guid = str(item.get("guid", ""))
                item["tripped"] = tripped(guid) if guid else False
            if args.json:
                print(json.dumps({"guids": entries}, indent=2))
            elif not entries:
                print("(no registered behavior GUIDs found)")
            else:
                for item in entries:
                    state_lbl = "TRIPPED" if item.get("tripped") else "normal"
                    bake_lbl = "baked" if item.get("baked") else f"{item.get('bake_days', '?')}d-bake"
                    print(f"  {item['guid']}  [{state_lbl}] ({item.get('component', '?')}, {bake_lbl}) — {item.get('summary', '')}")
            return 0
        if verb == "trip":
            res = trip(args.key, reason=args.reason, dry_run=bool(args.dry_run))
            if args.json or args.dry_run:
                print(json.dumps(res, indent=2))
            else:
                print(f"[TRIPPED] {res['key']} ({res['kind']}) -> {res['path']}")
            return 0
        if verb == "reset":
            res = reset(args.key, clear_all=bool(args.clear_all), dry_run=bool(args.dry_run))
            if args.json or args.dry_run:
                print(json.dumps(res, indent=2))
            else:
                print(f"[RESET] {res['target']} (removed={res['removed']}) -> {res['path']}")
            return 0
    except (OSError, ValueError, TimeoutError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"[killswitch] error: {exc}", file=sys.stderr)
        return 2
    return 2


def _print_human_status(info: Mapping[str, Any]) -> None:
    subs: Mapping[str, Any] = info.get("subsystems", {})
    guids: Mapping[str, Any] = info.get("tripped_guids", {})
    env_ks: Sequence[str] = info.get("env_killswitches", [])
    bg = bool(info.get("breakglass"))
    if not subs and not guids and not env_ks and not bg:
        print(f"All KillSwitches normal (none tripped). Table: {info['path']}")
        return
    print(f"KillSwitch state ({info['path']}):")
    if bg:
        print("  CE_BREAKGLASS: ACTIVE (hooks.pre_tool & hooks.anchor_guard paused)")
    if env_ks:
        print(f"  CE_KILLSWITCH env: {', '.join(env_ks)}")
    for k, meta in subs.items():
        reason = meta.get("reason", "") if isinstance(meta, dict) else ""
        print(f"  subsystem TRIPPED: {k}" + (f" — {reason}" if reason else ""))
    for g, meta in guids.items():
        reason = meta.get("reason", "") if isinstance(meta, dict) else ""
        print(f"  guid TRIPPED:      {g}" + (f" — {reason}" if reason else ""))
