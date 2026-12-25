"""Linux /proc, mountinfo, and PID-namespace inspection helpers for local promoted footprints."""
from __future__ import annotations

import errno
import os
from pathlib import Path
import sys
import time

_MAX_PROC_READ_BYTES = 1 << 20
_SEGMENT_DELIMITERS = frozenset(b"/\\\x00:;\t\r\n \"')]},=")
_LINUX_SYSTEM_DAEMON_COMMS = frozenset({
    "systemd", "(sd-pam)", "gpg-agent", "ssh-agent", "sshd",
    "dbus-daemon", "polkitd", "gnome-keyring-d",
    "sudo", "su", "passwd", "pkexec",
})
_CONTAINER_SCOPE_PREFIXES = (
    "docker-",
    "cri-containerd-",
    "containerd-",
    "podman-",
    "libpod-",
    "libpod_",
)
_CONTAINER_DIR_SEGMENTS = frozenset({"docker", "containerd", "podman", "libpod"})
_CONTAINER_SERVICE_TOKENS = ("docker", "containerd", "podman", "libpod")
_HOST_CONTAINER_RUNTIME_COMMS = frozenset({
    "containerd",
    "containerd-shim",
    "dockerd",
    "docker-proxy",
    "podman",
    "conmon",
    "runc",
    "crun",
})


def is_exited_error(error: OSError) -> bool:
    return isinstance(error, (FileNotFoundError, ProcessLookupError)) or error.errno in {
        errno.ENOENT, errno.ESRCH,
    }


def read_linux_proc_stat(pid: int, *, proc_root: Path = Path("/proc")) -> tuple[str, int] | None:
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


def read_self_pid_namespace(proc_root: Path = Path("/proc")) -> str | None:
    """Return ``readlink(/proc/self/ns/pid)`` (e.g. ``pid:[4026531836]``), or ``None``."""
    try:
        return os.readlink(str(proc_root / "self" / "ns" / "pid"))
    except OSError:
        return None


def _read_bounded_proc_file(path: Path, *, max_bytes: int = _MAX_PROC_READ_BYTES) -> tuple[bool, bytes]:
    try:
        with path.open("rb") as stream:
            data = stream.read(max_bytes + 1)
    except OSError as error:
        if is_exited_error(error):
            return (True, b"")
        return (False, b"")
    if len(data) > max_bytes:
        return (False, data[:max_bytes])
    return (True, data)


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


def _linux_proc_status_meta(proc_dir: Path) -> tuple[set[int], bool, str, tuple[int, ...]] | None:
    """Parse ``(uids, has_effective_caps, name, nspids)`` from ``/proc/<pid>/status``, or None."""
    try:
        status_text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    uids: set[int] = set()
    has_caps = False
    name = ""
    nspids: tuple[int, ...] = ()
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
        elif line.startswith("NSpid:"):
            parsed_ns: list[int] = []
            for part in line.split()[1:]:
                try:
                    parsed_ns.append(int(part))
                except ValueError:
                    parsed_ns = []
                    break
            nspids = tuple(parsed_ns)
    return (uids, has_caps, name, nspids)


def _cgroup_indicates_container(cgroup_text: str) -> bool:
    """Return True when a ``/proc/<pid>/cgroup`` body denotes a container rather than a host service."""
    for raw_line in cgroup_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        cgroup_path = parts[2] if len(parts) == 3 else line
        segments = [seg for seg in cgroup_path.split("/") if seg]
        for idx, seg in enumerate(segments):
            if seg.endswith(".service"):
                continue
            if seg.startswith(_CONTAINER_SCOPE_PREFIXES) or "kubepods" in seg:
                return True
            if seg in _CONTAINER_DIR_SEGMENTS and idx + 1 < len(segments):
                return True
    return False


def _cgroup_has_container_service_unit(cgroup_text: str) -> bool:
    for raw_line in cgroup_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(":", 2)
        cgroup_path = parts[2] if len(parts) == 3 else line
        for seg in cgroup_path.split("/"):
            if seg.endswith(".service") and any(tok in seg for tok in _CONTAINER_SERVICE_TOKENS):
                return True
    return False


def _linux_proc_comm(
    proc_dir: Path,
    status_meta: tuple[set[int], bool, str, tuple[int, ...]] | None,
) -> str | None:
    if status_meta is not None and status_meta[2]:
        return status_meta[2]
    try:
        comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        return comm or None
    except OSError:
        return None


def _linux_self_container_context(proc_root: Path) -> tuple[bool, str | None, int]:
    """Return ``(self_pid_isolated, self_mnt_ns, self_nspid_depth)`` for ``/proc/self``.

    ``self_pid_isolated`` is True only when ``/proc/self`` has concrete evidence of running
    inside an isolated container PID namespace (not ``--pid=host`` and not a host updater
    under a container-named ``.service`` unit like ``update-docker.service``).
    When ``/proc/self`` is containerized with ``--pid=host`` or a host-mounted ``/proc``,
    ``self_pid_isolated`` stays False and ``self_mnt_ns`` (from ``self/ns/mnt``) is returned
    so only processes proven to share the caller's own mount namespace (and not in a deeper
    nested PID namespace than ``self_nspid_depth``) are exempted.
    """
    try:
        self_cgroup = (proc_root / "self" / "cgroup").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        self_cgroup = ""
    try:
        pid1_cgroup = (proc_root / "1" / "cgroup").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        pid1_cgroup = ""
    self_meta = _linux_proc_status_meta(proc_root / "self")
    self_nspid_depth = len(self_meta[3]) if self_meta is not None and self_meta[3] else 1

    # Multi-entry caller NSpid proves proc_root belongs to an outer PID namespace (host or
    # outer container), so never enable global self_pid_isolated; scope only to own mnt ns.
    if self_nspid_depth > 1:
        try:
            return (False, os.readlink(str(proc_root / "self" / "ns" / "mnt")), self_nspid_depth)
        except OSError:
            return (False, None, self_nspid_depth)

    if self_cgroup and _cgroup_indicates_container(self_cgroup):
        if not pid1_cgroup or pid1_cgroup == self_cgroup:
            return (True, None, self_nspid_depth)
        # Caller has a container cgroup but a different PID 1 cgroup (--pid=host / shared PID ns): scope to own mnt ns.
        try:
            return (False, os.readlink(str(proc_root / "self" / "ns" / "mnt")), self_nspid_depth)
        except OSError:
            return (False, None, self_nspid_depth)

    if self_cgroup and _cgroup_has_container_service_unit(self_cgroup):
        comm = _linux_proc_comm(proc_root / "self", self_meta)
        if comm not in _HOST_CONTAINER_RUNTIME_COMMS and pid1_cgroup and pid1_cgroup == self_cgroup:
            return (True, None, self_nspid_depth)

    self_root = proc_root / "self" / "root"
    for sentinel in (".dockerenv", "run/.containerenv"):
        try:
            if (self_root / sentinel).exists():
                try:
                    return (False, os.readlink(str(proc_root / "self" / "ns" / "mnt")), self_nspid_depth)
                except OSError:
                    return (False, None, self_nspid_depth)
        except OSError:
            pass
    return (False, None, self_nspid_depth)


def _linux_in_foreign_container(
    proc_dir: Path,
    self_context: tuple[bool, str | None, int],
    *,
    status_meta: tuple[set[int], bool, str, tuple[int, ...]] | None = None,
) -> bool:
    self_pid_isolated, self_mnt_ns, self_nspid_depth = self_context
    meta = _linux_proc_status_meta(proc_dir) if status_meta is None else status_meta
    nspid_depth = len(meta[3]) if meta is not None else 0
    # Any process in a deeper nested PID namespace than the caller is always a foreign container.
    if nspid_depth > self_nspid_depth:
        return True
    if self_pid_isolated:
        return False
    if self_mnt_ns is not None:
        try:
            if os.readlink(str(proc_dir / "ns" / "mnt")) == self_mnt_ns:
                return False
        except OSError:
            pass
    # Multi-entry NSpid without a matching caller mount namespace denotes a sibling container
    # (e.g. `podman run --cgroups=disabled` under an arbitrary `.service` unit).
    if nspid_depth > 1:
        return True
    try:
        cgroup = (proc_dir / "cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        cgroup = ""
    if cgroup and _cgroup_indicates_container(cgroup):
        return True
    if cgroup and _cgroup_has_container_service_unit(cgroup):
        comm = _linux_proc_comm(proc_dir, meta)
        return comm not in _HOST_CONTAINER_RUNTIME_COMMS
    return False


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
    *,
    generations_dir: str = "generations",
) -> tuple[bool, tuple[bytes, ...], set[str]]:
    """Inspect a foreign container's ``mountinfo`` for mounts overlapping the footprint."""
    if footprint_mount is None:
        return (False, (), set())
    target_dev, target_dev_path = footprint_mount
    gen_dev_path = (
        f"/{generations_dir}"
        if target_dev_path == "/"
        else f"{target_dev_path.rstrip('/')}/{generations_dir}"
    )
    try:
        lines = (proc_dir / "mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as error:
        if is_exited_error(error):
            return (True, (), set())
        if error.errno == errno.EINVAL:
            try:
                pid = int(proc_dir.name)
            except ValueError:
                pid = -1
            if pid > 0:
                recheck = read_linux_proc_stat(pid, proc_root=proc_dir.parent)
                if recheck is None or recheck[0] in {"Z", "X", "x"}:
                    return (True, (), set())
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


def _linux_is_exempt_nondumpable(
    proc_dir: Path, status_meta: tuple[set[int], bool, str, tuple[int, ...]] | None,
) -> bool:
    if status_meta is not None:
        _uids, has_caps, name, _nspids = status_meta
        if has_caps or name in _LINUX_SYSTEM_DAEMON_COMMS:
            return True
    try:
        comm = (proc_dir / "comm").read_text(encoding="utf-8", errors="replace").strip()
        if comm in _LINUX_SYSTEM_DAEMON_COMMS:
            return True
    except OSError:
        pass
    return False


def linux_proc_matches_uid(
    entry: os.DirEntry[str],
    proc_dir: Path,
    target_uid: int,
    *,
    status_meta: tuple[set[int], bool, str, tuple[int, ...]] | None = None,
) -> bool | None:
    """Return True if process belongs to ``target_uid`` (including non-dumpable root-owned /proc dirs)."""
    try:
        st_uid = entry.stat(follow_symlinks=False).st_uid
    except OSError as error:
        return False if is_exited_error(error) else None
    if st_uid == target_uid:
        return True
    if st_uid != 0:
        return False
    meta = _linux_proc_status_meta(proc_dir) if status_meta is None else status_meta
    if meta is None:
        return None
    uids, _has_caps, _name, _nspids = meta
    if not uids:
        return None
    return target_uid in uids


def build_foreign_pid_namespace_index(
    proc_root: Path = Path("/proc"),
    *,
    deadline: float | None = None,
) -> tuple[bool, dict[str, dict[int, int]]]:
    """Scan ``proc_root`` once to map ``pid_ns -> {inner_pid: start_ticks}`` across containers.

    Returns ``(inconclusive, ns_index)``. ``inconclusive=True`` when scanning failed,
    ``deadline`` expired, or a foreign container's ``ns/pid`` or ``NSpid`` was unreadable.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return (True, {})
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return (True, {})

    self_context = _linux_self_container_context(proc_root)

    inconclusive = False
    ns_index: dict[str, dict[int, int]] = {}
    for entry in entries:
        if deadline is not None and time.monotonic() >= deadline:
            return (True, ns_index)
        if not entry.name.isdigit():
            continue
        host_pid = int(entry.name)
        proc_dir = Path(entry.path)
        proc_stat = read_linux_proc_stat(host_pid, proc_root=proc_root)
        if proc_stat is not None and proc_stat[0] in {"Z", "X", "x"}:
            continue
        try:
            proc_ns = os.readlink(str(proc_dir / "ns" / "pid"))
        except OSError as error:
            if not is_exited_error(error) and _linux_in_foreign_container(proc_dir, self_context):
                inconclusive = True
            continue
        meta = _linux_proc_status_meta(proc_dir)
        if meta is None or not meta[3]:
            if _linux_in_foreign_container(proc_dir, self_context, status_meta=meta):
                inconclusive = True
            continue
        inner_pid = meta[3][-1]
        observed_ticks = proc_stat[1] if proc_stat is not None else -1
        ns_index.setdefault(proc_ns, {})[inner_pid] = observed_ticks
    return (inconclusive, ns_index)


def foreign_pid_namespace_owner_alive(
    lease_pid_ns: str,
    owners: tuple[tuple[int, int | None], ...],
    *,
    proc_root: Path = Path("/proc"),
    deadline: float | None = None,
    ns_cache: dict[str, tuple[bool, dict[str, dict[int, int]]]] | None = None,
) -> bool:
    """Check whether any ``(ns_pid, expected_start_ticks)`` owner is alive inside ``lease_pid_ns``.

    Reuses ``ns_cache`` when provided so multiple foreign-namespace leases share one ``/proc`` scan.
    """
    owner_map = {ns_pid: expected_ticks for ns_pid, expected_ticks in owners if ns_pid > 0}
    if not owner_map:
        return False
    cache_key = str(proc_root)
    if ns_cache is not None and cache_key in ns_cache:
        inconclusive, ns_index = ns_cache[cache_key]
    else:
        inconclusive, ns_index = build_foreign_pid_namespace_index(proc_root, deadline=deadline)
        if ns_cache is not None:
            ns_cache[cache_key] = (inconclusive, ns_index)

    ns_pids = ns_index.get(lease_pid_ns)
    if ns_pids:
        for inner_pid, expected_ticks in owner_map.items():
            if inner_pid not in ns_pids:
                continue
            observed_ticks = ns_pids[inner_pid]
            if expected_ticks is not None and observed_ticks >= 0 and observed_ticks != expected_ticks:
                continue
            return True
    return inconclusive


def linux_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    prefixes: tuple[bytes, ...],
    generations_dir: str = "generations",
    proc_root: Path = Path("/proc"),
    self_pid: int | None = None,
    uid: int | None = None,
    deadline: float | None = None,
    max_proc_read_bytes: int = _MAX_PROC_READ_BYTES,
) -> frozenset[str]:
    if deadline is not None and time.monotonic() >= deadline:
        return candidates
    candidates_bytes = {os.fsencode(name): name for name in candidates}
    found: set[str] = set()
    incomplete = False
    del self_pid
    my_uid = os.getuid() if uid is None and hasattr(os, "getuid") else uid
    self_context = _linux_self_container_context(proc_root)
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
        proc_stat = read_linux_proc_stat(pid, proc_root=proc_root)
        if proc_stat is not None and proc_stat[0] in {"Z", "X", "x"}:
            continue

        in_foreign_ctr = _linux_in_foreign_container(proc_dir, self_context)
        proc_prefixes = prefixes
        ctr_lacks_mount = False
        ctr_has_mount = False
        if in_foreign_ctr:
            if not footprint_mount_loaded:
                footprint_mount = _linux_footprint_mount_identity(output, proc_root)
                footprint_mount_loaded = True
            mount_ok, ctr_prefixes, direct_gens = _linux_container_mount_prefixes(
                proc_dir, footprint_mount, generations_dir=generations_dir,
            )
            if direct_gens:
                found.update(direct_gens & candidates)
                if len(found) == len(candidates):
                    return frozenset(found)
            if ctr_prefixes:
                proc_prefixes = tuple(dict.fromkeys((*prefixes, *ctr_prefixes)))
                ctr_has_mount = True
            elif mount_ok and not direct_gens:
                ctr_lacks_mount = True
            elif not mount_ok:
                ctr_has_mount = True

        # Check container mount overlap BEFORE excluding different-UID container readers
        # (e.g. default root-owned Docker/Podman processes using a bind-mounted footprint).
        if my_uid is not None:
            uid_match = linux_proc_matches_uid(entry, proc_dir, my_uid)
            if uid_match is False:
                if not ctr_has_mount:
                    continue
            elif uid_match is None:
                if not ctr_lacks_mount:
                    incomplete = True
                continue

        proc_incomplete = False
        for fname in ("environ", "cmdline"):
            ok, blob = _read_bounded_proc_file(proc_dir / fname, max_bytes=max_proc_read_bytes)
            if blob:
                found.update(_extract_referenced_generations(blob, proc_prefixes, candidates_bytes))
                if len(found) == len(candidates):
                    return frozenset(found)
            if not ok:
                if len(blob) >= max_proc_read_bytes:
                    incomplete = True
                else:
                    proc_incomplete = True

        try:
            cwd_target = os.readlink(os.fsencode(str(proc_dir / "cwd")))
            found.update(_extract_referenced_generations(cwd_target, proc_prefixes, candidates_bytes))
            if len(found) == len(candidates):
                return frozenset(found)
        except OSError as error:
            if not is_exited_error(error):
                proc_incomplete = True

        try:
            with os.scandir(proc_dir / "fd") as fd_entries:
                for fd_entry in fd_entries:
                    if deadline is not None and time.monotonic() >= deadline:
                        return candidates
                    try:
                        link_target = os.readlink(os.fsencode(fd_entry.path))
                    except OSError as error:
                        if not is_exited_error(error):
                            proc_incomplete = True
                        continue
                    found.update(_extract_referenced_generations(link_target, proc_prefixes, candidates_bytes))
                    if len(found) == len(candidates):
                        return frozenset(found)
        except OSError as error:
            if not is_exited_error(error):
                proc_incomplete = True

        if proc_incomplete and not ctr_lacks_mount:
            if ctr_has_mount:
                incomplete = True
            else:
                status_meta = _linux_proc_status_meta(proc_dir)
                if not _linux_is_exempt_nondumpable(proc_dir, status_meta):
                    incomplete = True

    if incomplete:
        return candidates
    return frozenset(found)
