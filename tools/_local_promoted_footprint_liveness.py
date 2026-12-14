"""Live-process and PID-backed session-lease detection for local promoted footprints."""
from __future__ import annotations

from collections.abc import Iterable
import errno
import json
import os
from pathlib import Path, PurePosixPath
import stat
import subprocess
import sys
import time
from typing import Any
import uuid

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_winproc as _winproc

GENERATIONS_DIR = "generations"
SESSION_LEASES_SUFFIX = ".sessions"
RECLAIMING_SUFFIX = ".reclaiming"
SESSION_LEASE_SCHEMA = "copilot-extensions.generation-session-lease"
SESSION_LEASE_VERSION = 1
MAX_SESSION_LEASE_BYTES = 16384
_MAX_PROC_READ_BYTES = 1 << 20
_TEMP_LEASE_GRACE_SECONDS = 60.0
_SEGMENT_DELIMITERS = frozenset(b"/\\\x00:;\t\r\n \"')]},=")
_LINUX_SYSTEM_DAEMON_COMMS = frozenset({
    "systemd", "(sd-pam)", "gpg-agent", "ssh-agent", "sshd",
    "dbus-daemon", "polkitd", "gnome-keyring-d",
    "sudo", "su", "passwd", "pkexec",
})
_CONTAINER_CGROUP_TOKENS = ("docker-", "/docker/", "containerd", "kubepods", "podman")


def _is_linked_stat(info: os.stat_result) -> bool:
    return bool(stat.S_ISLNK(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400))


def _is_ordinary_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and not _is_linked_stat(info)


def session_leases_dir(output: Path, generation_name: str) -> Path:
    """Return the hidden per-generation directory holding PID-backed session leases."""
    return output / GENERATIONS_DIR / f".{generation_name}{SESSION_LEASES_SUFFIX}"


def reclaiming_marker_path(output: Path, generation_name: str) -> Path:
    """Return the hidden reclamation tombstone coordinating pruning with lease writers."""
    return output / GENERATIONS_DIR / f".{generation_name}{RECLAIMING_SUFFIX}"


def create_reclaiming_marker(output: Path, generation_name: str) -> Path | None:
    """Publish an ordinary reclamation tombstone for ``generation_name`` (or reuse a stale ordinary one)."""
    marker = reclaiming_marker_path(output, generation_name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(marker), flags, 0o600)
    except FileExistsError:
        try:
            info = marker.lstat()
        except OSError:
            return None
        if _is_linked_stat(info) or not stat.S_ISREG(info.st_mode):
            return None
        return marker
    except OSError:
        return None
    try:
        os.write(fd, f"{os.getpid()}\n".encode("utf-8"))
    except OSError:
        pass
    finally:
        os.close(fd)
    return marker


def normalize_protected_generations(names: Iterable[str] | None) -> frozenset[str]:
    """Normalize explicit protected generation names (bare ``<gen-id>`` or ``generations/<gen-id>``)."""
    if names is None:
        return frozenset()
    normalized: set[str] = set()
    for raw in names:
        if (
            not isinstance(raw, str)
            or not raw
            or raw != raw.strip()
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)
            or "\\" in raw
            or ":" in raw
            or raw.startswith("/")
        ):
            raise ValueError(f"Invalid protected generation name: {raw!r}")
        parts = PurePosixPath(raw).parts
        if len(parts) == 2 and parts[0] == GENERATIONS_DIR:
            gen_name = parts[1]
        elif len(parts) == 1:
            gen_name = parts[0]
        else:
            raise ValueError(
                f"Protected generation must be '<gen-id>' or '{GENERATIONS_DIR}/<gen-id>': {raw!r}"
            )
        if not gen_name or gen_name in {".", ".."} or gen_name.startswith("."):
            raise ValueError(f"Invalid protected generation name: {raw!r}")
        normalized.add(gen_name)
    return frozenset(normalized)


def _read_linux_proc_stat(pid: int, *, proc_root: Path = Path("/proc")) -> tuple[str, int] | None:
    """Return ``(state, start_ticks)`` from ``/proc/<pid>/stat``, or ``None`` if exited."""
    stat_path = proc_root / str(pid) / "stat"
    try:
        raw = stat_path.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError):
        return None
    except PermissionError:
        return ("?", -1)
    except OSError as error:
        if error.errno in {errno.ENOENT, errno.ESRCH}:
            return None
        return ("?", -1)
    rparen = raw.rfind(")")
    if rparen < 0:
        return ("?", -1)
    fields = raw[rparen + 2:].split()
    if len(fields) <= 19:
        return ("?", -1)
    state = fields[0]
    try:
        start_ticks = int(fields[19])
    except ValueError:
        start_ticks = -1
    return (state, start_ticks)


def current_process_start_ticks(pid: int, *, proc_root: Path = Path("/proc")) -> int | None:
    """Return a platform-specific process start-time token for PID-reuse detection, if available."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform == "win32":
        return _winproc.read_windows_start_ticks(pid)
    if proc_root.is_dir():
        parsed = _read_linux_proc_stat(pid, proc_root=proc_root)
        if parsed is not None and parsed[1] >= 0:
            return parsed[1]
    return None


def _remaining_timeout(default_seconds: float, deadline: float | None) -> float | None:
    if deadline is None:
        return default_seconds
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(default_seconds, remaining)


def _batch_darwin_start_ids(
    pids: Iterable[int], *, deadline: float | None = None,
) -> dict[int, str | None] | None:
    """Batch-query canonical UTC ``ps -o pid=,lstart=`` for unique ``pids`` on macOS.

    Returns ``None`` on timeout/launch error (inconclusive); otherwise maps every queried PID
    to its trimmed start string or ``None`` if absent from output.
    """
    unique = sorted({p for p in pids if not isinstance(p, bool) and isinstance(p, int) and p > 0})
    if not unique or sys.platform != "darwin":
        return {}
    timeout = _remaining_timeout(3.0, deadline)
    if timeout is None:
        return None
    env = {**os.environ, "LC_ALL": "C", "TZ": "UTC"}
    try:
        proc = subprocess.run(
            ["ps", "-p", ",".join(str(p) for p in unique), "-o", "pid=,lstart="],
            env=env,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode not in {0, 1} or (proc.returncode == 1 and bool(proc.stderr.strip())):
        return None
    observed: dict[int, str | None] = {p: None for p in unique}
    for line in proc.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            pid_val = int(parts[0])
            if pid_val in observed:
                observed[pid_val] = parts[1].strip() or None
    return observed


def _read_darwin_start_id(pid: int, *, deadline: float | None = None) -> str | None:
    """Return canonical UTC ``ps -o lstart=`` creation timestamp for ``pid`` on macOS."""
    batch = _batch_darwin_start_ids((pid,), deadline=deadline)
    if not batch:
        return None
    return batch.get(pid)


def current_process_start_id(pid: int) -> str | None:
    """Return a string creation identity for ``pid`` on platforms without integer start ticks."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if sys.platform == "darwin":
        return _read_darwin_start_id(pid)
    return None


def pid_is_alive(
    pid: int,
    *,
    start_ticks: int | None = None,
    start_id: str | None = None,
    proc_root: Path = Path("/proc"),
    deadline: float | None = None,
    start_id_cache: dict[int, str | None] | None = None,
) -> bool:
    """True when ``pid`` is a running (non-zombie) process matching optional creation identity."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if deadline is not None and time.monotonic() >= deadline:
        return True
    expected_ticks = (
        start_ticks
        if not isinstance(start_ticks, bool) and isinstance(start_ticks, int) and start_ticks >= 0
        else None
    )
    expected_id = start_id.strip() if isinstance(start_id, str) and start_id.strip() else None
    if sys.platform == "win32":
        return _winproc.windows_pid_is_alive(pid, expected_ticks=expected_ticks)

    if sys.platform != "darwin" and proc_root.is_dir():
        parsed = _read_linux_proc_stat(pid, proc_root=proc_root)
        if parsed is None:
            return False
        state, observed_ticks = parsed
        if state in {"Z", "X", "x"}:
            return False
        if expected_ticks is not None and observed_ticks >= 0 and observed_ticks != expected_ticks:
            return False
        return True

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    if expected_id is not None and sys.platform == "darwin":
        if start_id_cache is not None and pid in start_id_cache:
            observed_id = start_id_cache[pid]
        else:
            observed_id = _read_darwin_start_id(pid, deadline=deadline)
            if start_id_cache is not None:
                start_id_cache[pid] = observed_id
        if observed_id is not None and observed_id != expected_id:
            return False
    return True


def _read_ordinary_lease_bytes(path: Path) -> bytes | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_SESSION_LEASE_BYTES:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(MAX_SESSION_LEASE_BYTES + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return data if len(data) <= MAX_SESSION_LEASE_BYTES else None


def _optional_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return int(value) if value >= 0 else None
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isascii() and stripped.isdigit():
            return int(stripped)
    return None


def _optional_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def has_live_session_leases(
    output: Path,
    generation_name: str,
    *,
    now: float | None = None,
    stale_corrupt_seconds: float = 300.0,
    proc_root: Path = Path("/proc"),
    deadline: float | None = None,
    start_id_cache: dict[int, str | None] | None = None,
) -> bool:
    """Return True if any PID-backed session lease for ``generation_name`` is still alive.

    Confirmed-dead lease files are removed during inspection so stale leases self-clean.
    Conservatively returns True if ``deadline`` expires before inspection finishes.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return True
    current_time = time.time() if now is None else now
    sessions_dir = session_leases_dir(output, generation_name)
    if not _is_ordinary_dir(sessions_dir):
        return False

    any_live = False
    try:
        entries = list(sessions_dir.iterdir())
    except OSError:
        return True

    parsed_leases: list[tuple[Path, int | None, int | None, str | None, int | None, int | None, str | None]] = []
    darwin_pids_needed: set[int] = set()
    cache = start_id_cache if start_id_cache is not None else {}

    for entry in entries:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        try:
            info = entry.lstat()
        except OSError:
            continue
        if _is_linked_stat(info) or not stat.S_ISREG(info.st_mode):
            continue
        if entry.name.endswith(".tmp"):
            if current_time - info.st_mtime < _TEMP_LEASE_GRACE_SECONDS:
                any_live = True
            else:
                entry.unlink(missing_ok=True)
            continue
        if not entry.name.endswith(".json"):
            continue

        raw = _read_ordinary_lease_bytes(entry)
        parsed: Any = None
        if raw is not None:
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeError, ValueError):
                parsed = None
        if (
            not isinstance(parsed, dict)
            or parsed.get("schema") != SESSION_LEASE_SCHEMA
            or parsed.get("version") != SESSION_LEASE_VERSION
            or (
                "generation" in parsed
                and parsed.get("generation") != generation_name
            )
        ):
            if current_time - info.st_mtime >= stale_corrupt_seconds:
                entry.unlink(missing_ok=True)
            else:
                any_live = True
            continue

        pid = _optional_int(parsed.get("pid"))
        pid_ticks = _optional_int(parsed.get("process_start_ticks"))
        pid_start_id = _optional_str(parsed.get("process_start_id"))
        ppid = _optional_int(parsed.get("ppid"))
        ppid_ticks = _optional_int(parsed.get("ppid_start_ticks"))
        ppid_start_id = _optional_str(parsed.get("ppid_start_id"))
        parsed_leases.append((entry, pid, pid_ticks, pid_start_id, ppid, ppid_ticks, ppid_start_id))
        if sys.platform == "darwin":
            if pid is not None and pid > 0 and pid_start_id is not None and pid not in cache:
                darwin_pids_needed.add(pid)
            if ppid is not None and ppid > 0 and ppid_start_id is not None and ppid not in cache:
                darwin_pids_needed.add(ppid)

    if darwin_pids_needed:
        batched = _batch_darwin_start_ids(darwin_pids_needed, deadline=deadline)
        if batched is None:
            return True
        cache.update(batched)

    for entry, pid, pid_ticks, pid_start_id, ppid, ppid_ticks, ppid_start_id in parsed_leases:
        if deadline is not None and time.monotonic() >= deadline:
            return True
        lease_live = (
            (
                pid is not None
                and pid > 0
                and pid_is_alive(
                    pid, start_ticks=pid_ticks, start_id=pid_start_id,
                    proc_root=proc_root, deadline=deadline, start_id_cache=cache,
                )
            )
            or (
                ppid is not None
                and ppid > 0
                and pid_is_alive(
                    ppid, start_ticks=ppid_ticks, start_id=ppid_start_id,
                    proc_root=proc_root, deadline=deadline, start_id_cache=cache,
                )
            )
        )
        if lease_live:
            any_live = True
        else:
            entry.unlink(missing_ok=True)

    if not any_live:
        try:
            sessions_dir.rmdir()
        except OSError:
            pass
    return any_live


def write_session_lease(
    output: Path,
    generation_name: str,
    *,
    pid: int | None = None,
    ppid: int | None = None,
    plugin: str = "",
    session_id: str = "",
    proc_root: Path = Path("/proc"),
) -> Path | None:
    """Atomically write a PID-backed session lease file synchronized against reclamation.

    Returns ``None`` if the generation is already being reclaimed or no longer exists.
    """
    gen_dir = output / GENERATIONS_DIR / generation_name
    reclaim_marker = reclaiming_marker_path(output, generation_name)
    if os.path.lexists(reclaim_marker) or not _is_ordinary_dir(gen_dir):
        return None
    target_pid = os.getpid() if pid is None else pid
    sessions_dir = session_leases_dir(output, generation_name)
    sessions_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    if not _is_ordinary_dir(sessions_dir):
        raise OSError(f"Session leases path is not an ordinary directory: {sessions_dir}")
    payload: dict[str, Any] = {
        "schema": SESSION_LEASE_SCHEMA,
        "version": SESSION_LEASE_VERSION,
        "generation": generation_name,
        "pid": target_pid,
    }
    pid_ticks = current_process_start_ticks(target_pid, proc_root=proc_root)
    if pid_ticks is not None:
        payload["process_start_ticks"] = pid_ticks
    pid_start_id = current_process_start_id(target_pid)
    if pid_start_id is not None:
        payload["process_start_id"] = pid_start_id
    if ppid is not None and ppid > 0:
        payload["ppid"] = ppid
        ppid_ticks = current_process_start_ticks(ppid, proc_root=proc_root)
        if ppid_ticks is not None:
            payload["ppid_start_ticks"] = ppid_ticks
        ppid_start_id = current_process_start_id(ppid)
        if ppid_start_id is not None:
            payload["ppid_start_id"] = ppid_start_id
    if plugin:
        payload["plugin"] = plugin
    if session_id:
        payload["session_id"] = session_id

    safe_plugin = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (plugin or "session"))[:48]
    final_path = sessions_dir / f"{safe_plugin}-{target_pid}-{uuid.uuid4().hex[:8]}.json"
    temp_path = sessions_dir / f".{final_path.name}.{uuid.uuid4().hex[:8]}.tmp"
    encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(temp_path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(encoded)
            stream.flush()
        os.replace(temp_path, final_path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        temp_path.unlink(missing_ok=True)
        raise
    # Dekker post-publish check: if reclamation started before we finished renaming, back off cleanly.
    if os.path.lexists(reclaim_marker) or not _is_ordinary_dir(gen_dir):
        final_path.unlink(missing_ok=True)
        return None
    return final_path


def _generation_prefixes_bytes(output: Path) -> tuple[bytes, ...]:
    candidates: list[str] = []
    gen_dir = output / GENERATIONS_DIR
    for raw in (str(gen_dir), str(gen_dir.resolve())):
        trimmed = raw.rstrip("/\\")
        for sep in ("/", os.sep):
            pref = trimmed + sep
            if pref not in candidates:
                candidates.append(pref)
    return tuple(os.fsencode(item) for item in candidates)


def _extract_referenced_generations(
    blob: bytes,
    prefixes: tuple[bytes, ...],
    candidates_bytes: dict[bytes, str],
) -> set[str]:
    found: set[str] = set()
    if not blob:
        return found
    blob_len = len(blob)
    for prefix in prefixes:
        start = 0
        prefix_len = len(prefix)
        while True:
            idx = blob.find(prefix, start)
            if idx < 0:
                break
            seg_start = idx + prefix_len
            seg_end = seg_start
            while seg_end < blob_len and blob[seg_end] not in _SEGMENT_DELIMITERS:
                seg_end += 1
            segment = blob[seg_start:seg_end]
            matched = candidates_bytes.get(segment)
            if matched is not None:
                found.add(matched)
                if len(found) == len(candidates_bytes):
                    return found
            start = seg_end if seg_end > seg_start else seg_start + 1
    return found


def _is_exited_error(error: OSError) -> bool:
    return isinstance(error, (FileNotFoundError, ProcessLookupError)) or error.errno in {
        errno.ENOENT, errno.ESRCH,
    }


def _read_bounded_proc_file(path: Path) -> tuple[bool, bytes]:
    """Read up to ``_MAX_PROC_READ_BYTES``; return ``(complete, data)``.

    Missing/exited processes return ``(True, b"")``. Permission errors or reads truncated
    at ``_MAX_PROC_READ_BYTES`` return ``(False, prefix)``.
    """
    try:
        with path.open("rb") as stream:
            data = stream.read(_MAX_PROC_READ_BYTES + 1)
    except OSError as error:
        if _is_exited_error(error):
            return (True, b"")
        return (False, b"")
    if len(data) > _MAX_PROC_READ_BYTES:
        return (False, data[:_MAX_PROC_READ_BYTES])
    return (True, data)


def _linux_proc_status_meta(proc_dir: Path) -> tuple[set[int], bool, str] | None:
    """Parse ``(uids, has_effective_caps, name)`` from ``/proc/<pid>/status``, or None."""
    try:
        status_text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    uids: set[int] = set()
    has_caps = False
    name = ""
    for line in status_text.splitlines():
        if line.startswith("Name:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("Uid:"):
            for part in line.split()[1:]:
                try:
                    uids.add(int(part))
                except ValueError:
                    return None
        elif line.startswith("CapEff:"):
            cap_hex = line.split(":", 1)[1].strip()
            has_caps = bool(cap_hex) and any(ch != "0" for ch in cap_hex)
    return (uids, has_caps, name)


def _linux_in_foreign_container(proc_dir: Path, self_in_container: bool) -> bool:
    if self_in_container:
        return False
    try:
        cgroup = (proc_dir / "cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(token in cgroup for token in _CONTAINER_CGROUP_TOKENS)


def _unescape_mountinfo_path(raw: str) -> str:
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _paths_overlap_posix(left: str, right: str) -> bool:
    norm_l = "/" if left == "/" else left.rstrip("/")
    norm_r = "/" if right == "/" else right.rstrip("/")
    if norm_l == "/" or norm_r == "/" or norm_l == norm_r:
        return True
    return norm_l.startswith(norm_r + "/") or norm_r.startswith(norm_l + "/")


def _linux_footprint_mount_identity(
    output: Path, proc_root: Path,
) -> tuple[str, str] | None:
    if sys.platform == "win32":
        return None
    try:
        resolved = output.resolve()
        st = resolved.stat()
        target_dev = f"{os.major(st.st_dev)}:{os.minor(st.st_dev)}"
    except (OSError, AttributeError):
        return None
    resolved_posix = resolved.as_posix()
    best_mp = ""
    best_root = "/"
    try:
        for line in (proc_root / "self" / "mountinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            parts = line.split(" - ", 1)[0].split()
            if len(parts) < 5 or parts[2] != target_dev:
                continue
            mp = _unescape_mountinfo_path(parts[4])
            if (resolved_posix == mp or mp == "/" or resolved_posix.startswith(mp.rstrip("/") + "/")) and len(mp) > len(best_mp):
                best_mp = mp
                best_root = _unescape_mountinfo_path(parts[3])
    except OSError:
        return (target_dev, resolved_posix)
    if not best_mp:
        return (target_dev, resolved_posix)
    rel = "" if resolved_posix == best_mp else resolved_posix[len(best_mp.rstrip("/")):]
    dev_path = ("/" + rel.lstrip("/")) if best_root == "/" else (best_root.rstrip("/") + rel)
    return (target_dev, dev_path)


def _linux_container_mount_prefixes(
    proc_dir: Path,
    footprint_mount: tuple[str, str] | None,
) -> tuple[bool, tuple[bytes, ...], set[str]]:
    """Inspect a foreign container's ``mountinfo`` for mounts overlapping the footprint.

    Returns ``(ok, container_gen_prefixes, directly_mounted_gens)``. ``ok=False`` means
    mountinfo was unreadable/unavailable (caller must treat container as inconclusive).
    """
    if footprint_mount is None:
        return (False, (), set())
    target_dev, target_dev_path = footprint_mount
    gen_dev_path = (
        f"/{GENERATIONS_DIR}"
        if target_dev_path == "/"
        else f"{target_dev_path.rstrip('/')}/{GENERATIONS_DIR}"
    )
    try:
        lines = (proc_dir / "mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return (False, (), set())
    if not lines:
        return (False, (), set())

    prefixes: list[bytes] = []
    direct_gens: set[str] = set()
    for line in lines:
        parts = line.split(" - ", 1)[0].split()
        if len(parts) < 5 or parts[2] != target_dev:
            continue
        root = _unescape_mountinfo_path(parts[3])
        mp = _unescape_mountinfo_path(parts[4])
        norm_root = "/" if root == "/" else root.rstrip("/")
        norm_mp = "/" if mp == "/" else mp.rstrip("/")
        if not _paths_overlap_posix(norm_root, target_dev_path):
            continue
        if norm_root == "/" or gen_dev_path == norm_root or gen_dev_path.startswith(norm_root + "/"):
            rel = "" if gen_dev_path == norm_root else gen_dev_path[len(norm_root):].lstrip("/")
            mapped = (f"/{rel}" if norm_mp == "/" else (f"{norm_mp}/{rel}" if rel else norm_mp)).rstrip("/") + "/"
            encoded = os.fsencode(mapped)
            if encoded not in prefixes:
                prefixes.append(encoded)
        elif norm_root.startswith(gen_dev_path + "/"):
            seg = norm_root[len(gen_dev_path) + 1:].split("/", 1)[0]
            if seg and not seg.startswith("."):
                direct_gens.add(seg)
    return (True, tuple(prefixes), direct_gens)


def _linux_is_exempt_nondumpable(proc_dir: Path, status_meta: tuple[set[int], bool, str] | None) -> bool:
    """True for Linux privileged/capability helpers and OS session daemons (systemd/gpg-agent/sshd)."""
    if status_meta is not None:
        _uids, has_caps, name = status_meta
        if has_caps or name in _LINUX_SYSTEM_DAEMON_COMMS:
            return True
    try:
        comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        if comm in _LINUX_SYSTEM_DAEMON_COMMS:
            return True
    except OSError:
        pass
    return False


def _linux_proc_matches_uid(
    entry: os.DirEntry[str],
    proc_dir: Path,
    target_uid: int,
    *,
    status_meta: tuple[set[int], bool, str] | None = None,
) -> bool | None:
    """Return True if process belongs to ``target_uid`` (including non-dumpable root-owned /proc dirs).

    Returns ``False`` when confirmed another user, ``None`` if exited or unreadable status.
    """
    try:
        st_uid = entry.stat(follow_symlinks=False).st_uid
    except OSError as error:
        return False if _is_exited_error(error) else None
    if st_uid == target_uid:
        return True
    if st_uid != 0:
        return False
    meta = _linux_proc_status_meta(proc_dir) if status_meta is None else status_meta
    if meta is None:
        return None
    uids, _has_caps, _name = meta
    if not uids:
        return None
    return target_uid in uids


def _linux_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    proc_root: Path = Path("/proc"),
    self_pid: int | None = None,
    uid: int | None = None,
    deadline: float | None = None,
) -> frozenset[str]:
    if deadline is not None and time.monotonic() >= deadline:
        return candidates
    prefixes = _generation_prefixes_bytes(output)
    candidates_bytes = {os.fsencode(name): name for name in candidates}
    found: set[str] = set()
    incomplete = False
    del self_pid  # Inspect the updater's own PID too (cwd / COPILOT_PLUGIN_ROOT).
    my_uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    self_in_container = False
    try:
        self_cgroup = (proc_root / "self" / "cgroup").read_text(encoding="utf-8", errors="replace")
        self_in_container = any(token in self_cgroup for token in _CONTAINER_CGROUP_TOKENS)
    except OSError:
        pass
    footprint_mount: tuple[str, str] | None = None
    footprint_mount_loaded = False

    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return candidates

    for entry in entries:
        if deadline is not None and time.monotonic() >= deadline:
            return candidates
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        proc_dir = Path(entry.path)
        proc_stat = _read_linux_proc_stat(pid, proc_root=proc_root)
        if proc_stat is not None and proc_stat[0] in {"Z", "X", "x"}:
            continue
        status_meta: tuple[set[int], bool, str] | None = None
        if my_uid is not None:
            uid_match = _linux_proc_matches_uid(entry, proc_dir, my_uid)
            if uid_match is False:
                continue
            if uid_match is None:
                incomplete = True
                continue

        # Always inspect readable references even for container processes (bind-mounted footprints);
        # translate foreign-container bind mounts via mountinfo so differently named mount points match.
        in_foreign_ctr = _linux_in_foreign_container(proc_dir, self_in_container)
        proc_prefixes = prefixes
        ctr_lacks_mount = False
        if in_foreign_ctr:
            if not footprint_mount_loaded:
                footprint_mount = _linux_footprint_mount_identity(output, proc_root)
                footprint_mount_loaded = True
            mount_ok, ctr_prefixes, direct_gens = _linux_container_mount_prefixes(proc_dir, footprint_mount)
            if direct_gens:
                found.update(direct_gens & candidates)
                if len(found) == len(candidates):
                    return frozenset(found)
            if ctr_prefixes:
                proc_prefixes = tuple(dict.fromkeys((*prefixes, *ctr_prefixes)))
            elif mount_ok and not direct_gens:
                ctr_lacks_mount = True

        proc_incomplete = False
        for fname in ("environ", "cmdline"):
            ok, blob = _read_bounded_proc_file(proc_dir / fname)
            if blob:
                found.update(_extract_referenced_generations(blob, proc_prefixes, candidates_bytes))
                if len(found) == len(candidates):
                    return frozenset(found)
            if not ok:
                # Truncation is always incomplete; EACCES is ignored only for exempt OS daemons/unmounted containers.
                if len(blob) >= _MAX_PROC_READ_BYTES:
                    incomplete = True
                else:
                    proc_incomplete = True

        try:
            cwd_target = os.readlink(os.fsencode(str(proc_dir / "cwd")))
            found.update(_extract_referenced_generations(cwd_target, proc_prefixes, candidates_bytes))
            if len(found) == len(candidates):
                return frozenset(found)
        except OSError as error:
            if not _is_exited_error(error):
                proc_incomplete = True

        try:
            with os.scandir(proc_dir / "fd") as fd_entries:
                for fd_entry in fd_entries:
                    if deadline is not None and time.monotonic() >= deadline:
                        return candidates
                    try:
                        link_target = os.readlink(os.fsencode(fd_entry.path))
                    except OSError as error:
                        if not _is_exited_error(error):
                            proc_incomplete = True
                        continue
                    found.update(_extract_referenced_generations(link_target, proc_prefixes, candidates_bytes))
                    if len(found) == len(candidates):
                        return frozenset(found)
        except OSError as error:
            if not _is_exited_error(error):
                proc_incomplete = True

        if proc_incomplete and not ctr_lacks_mount:
            status_meta = _linux_proc_status_meta(proc_dir)
            if not _linux_is_exempt_nondumpable(proc_dir, status_meta):
                incomplete = True

    if incomplete:
        return candidates
    return frozenset(found)


def _darwin_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    uid: int | None = None,
    deadline: float | None = None,
) -> frozenset[str]:
    """Inspect macOS process args, environment (``ps -E``), and cwd/open files (``lsof -F n``).

    Conservatively retains ``candidates`` whenever absence of live references cannot be proven
    or ``deadline`` expires.
    """
    prefixes = _generation_prefixes_bytes(output)
    candidates_bytes = {os.fsencode(name): name for name in candidates}
    found: set[str] = set()
    target_uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    if target_uid is None:
        return candidates

    ps_timeout = _remaining_timeout(5.0, deadline)
    if ps_timeout is None:
        return candidates
    try:
        ps_proc = subprocess.run(
            ["ps", "-E", "-u", str(target_uid), "-ww", "-o", "command="],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=ps_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return candidates
    if ps_proc.returncode != 0:
        return candidates
    if ps_proc.stdout:
        found.update(_extract_referenced_generations(ps_proc.stdout, prefixes, candidates_bytes))
        if len(found) == len(candidates):
            return frozenset(found)

    lsof_timeout = _remaining_timeout(5.0, deadline)
    if lsof_timeout is None:
        return candidates
    try:
        lsof_proc = subprocess.run(
            ["lsof", "-n", "-P", "-w", "-u", str(target_uid), "-F", "n"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            timeout=lsof_timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return candidates
    if lsof_proc.returncode not in {0, 1} or (lsof_proc.returncode == 1 and bool(lsof_proc.stderr.strip())):
        return candidates
    if lsof_proc.stdout:
        found.update(_extract_referenced_generations(lsof_proc.stdout, prefixes, candidates_bytes))
    return frozenset(found)


def _windows_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    self_pid: int | None = None,
    deadline: float | None = None,
    list_processes: Any = None,
    inspect_process: Any = None,
) -> frozenset[str]:
    return _winproc.windows_process_generations(
        output,
        candidates,
        generations_dir=GENERATIONS_DIR,
        self_pid=self_pid,
        deadline=deadline,
        list_processes=list_processes,
        inspect_process=inspect_process,
    )


def live_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    proc_root: Path = Path("/proc"),
    deadline: float | None = None,
) -> frozenset[str]:
    """Return subset of ``candidates`` currently referenced by any live host process."""
    if not candidates:
        return frozenset()
    if deadline is not None and time.monotonic() >= deadline:
        return candidates
    if sys.platform == "win32":
        return _windows_process_generations(output, candidates, deadline=deadline)
    if proc_root.is_dir():
        return _linux_process_generations(output, candidates, proc_root=proc_root, deadline=deadline)
    if sys.platform == "darwin":
        return _darwin_process_generations(output, candidates, deadline=deadline)
    return candidates
