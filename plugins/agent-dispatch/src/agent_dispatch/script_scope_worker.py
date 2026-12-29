"""Verify independent native custody before a scoped script worker may execute."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

from agent_procutil._daemon_instance_identity import birth_identity, identity_state

_LIMIT = 16 * 1024
_NONCE = re.compile(r"[0-9a-f]{32}")
_FAILED = "launch-failed.json"
_PREPARING = ".preparing-"
_LINUX_DOMAIN = re.compile(r"linux:([0-9a-f-]{36}):([1-9][0-9]*)")
_INITIAL_PID_NS = 0xEFFFFFFC  # Linux procfs PROC_PID_INIT_INO
_CGROUP_ROOT = Path("/sys/fs/cgroup")


def _cgroup(pid: int) -> str:
    rows = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8").splitlines()
    paths = [line.removeprefix("0::") for line in rows if line.startswith("0::")]
    if len(paths) != 1 or not paths[0].startswith("/") or ".." in PurePosixPath(paths[0]).parts:
        raise ValueError("unqualified unified cgroup")
    return paths[0]


def require_unified_cgroup() -> None:
    _cgroup_view()
    _cgroup(os.getpid())


def _cgroup_namespace() -> int:
    return Path("/proc/self/ns/cgroup").stat().st_ino


def _mountinfo() -> str:
    return Path("/proc/self/mountinfo").read_text(encoding="ascii")


def _cgroup_root_identity() -> list[int]:
    if not (_CGROUP_ROOT / "cgroup.controllers").is_file():
        raise ValueError("script worker requires a full unified cgroup v2 mount")
    info = _CGROUP_ROOT.stat()
    return [info.st_dev, info.st_ino]


def _cgroup_view(raw: str | None = None) -> list[int]:
    mount = str(_CGROUP_ROOT)
    roots: list[tuple[str, str]] = []
    for line in (_mountinfo() if raw is None else raw).splitlines():
        left, separator, right = line.partition(" - ")
        fields = left.split()
        if not separator or len(fields) < 6:
            raise ValueError("invalid script worker mount information")
        target = fields[4]
        if target.startswith(mount + "/"):
            raise ValueError("script worker cannot qualify an overmounted cgroup tree")
        if target == mount:
            roots.append((fields[3], right.split(" ", 1)[0]))
    if roots != [("/", "cgroup2")]:
        raise ValueError("script worker requires a full unified cgroup v2 mount")
    return _cgroup_root_identity()


def _directory(task_file: Path) -> Path:
    if sys.platform != "linux":
        raise ValueError("native script receipt requires Linux")
    folder = task_file.parent
    info = folder.lstat()
    if (
        not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
        or stat.S_IMODE(info.st_mode) != 0o700 or folder.resolve(strict=True) != folder
        or _NONCE.fullmatch(folder.name) is None or task_file.name != "task.json"
    ):
        raise ValueError("unqualified native script receipt directory")
    return folder


def _read_receipt(path: Path) -> dict[str, Any]:
    if sys.platform != "linux":
        raise ValueError("native script receipt requires Linux")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > _LIMIT):
            raise ValueError("unqualified native script receipt")
        raw = stream.read(_LIMIT + 1)
    data = json.loads(raw)
    if len(raw) > _LIMIT or not isinstance(data, dict):
        raise ValueError("invalid native script receipt")
    return data


def _receipt(task_file: Path, binding: dict[str, Any]) -> dict[str, Any]:
    folder = _directory(task_file)
    data = _read_receipt(folder / "started.json")
    expected_unit = f"agent-daemon-{folder.name}.scope"
    pid, birth, cgroup = (data.get(key) for key in ("pid", "birth", "cgroup"))
    if (
        data.get("binding") != binding or binding.get("scope") != expected_unit
        or type(pid) is not int or pid <= 0 or not isinstance(birth, str)
        or not birth.startswith("linux:")
        or not isinstance(cgroup, str) or not cgroup.startswith("/")
        or ".." in PurePosixPath(cgroup).parts or PurePosixPath(cgroup).name != expected_unit
    ):
        raise ValueError("native script receipt does not match the reservation")
    return data


def verdict(task_file: Path, binding: dict[str, Any]) -> str:
    try:
        if launch_failed(task_file, binding):
            return "gone"
        entry = _receipt(task_file, binding)
        pid, birth, cgroup = (entry[key] for key in ("pid", "birth", "cgroup"))
        origin = {
            "domain": birth.rsplit(":", 1)[0], "host": entry.get("host"),
        }
        if origin["host"] is None or not _same_receipt_origin(origin):
            return "unknown"
        if origin["domain"] != _failure_domain():
            return "gone"  # Exact origin checks above prove a reboot of the original host.
        if entry.get("cgroup_ns") != _cgroup_namespace():
            return "unknown"
        state = identity_state(pid, birth)
        if state == "matching":
            exact = _cgroup(pid) == cgroup and identity_state(pid, birth) == state
            return "live" if exact else "unknown"
        if state in {"dead", "reused"}:
            mountinfo = _mountinfo()
            view = _cgroup_view(mountinfo)
            if entry.get("cgroup_view") != view:
                return "unknown"
            events = _CGROUP_ROOT / cgroup.lstrip("/") / "cgroup.events"
            try:
                empty = "populated 0" in events.read_text("ascii").splitlines()
            except FileNotFoundError:
                try:
                    events.parent.lstat()
                except FileNotFoundError:
                    empty = True
                else:
                    empty = False
            if empty and _mountinfo() == mountinfo and _cgroup_root_identity() == view:
                return "gone"
    except (OSError, ValueError, RuntimeError):
        pass
    return "unknown"


def _failure_domain() -> str:
    return birth_identity(os.getpid()).rsplit(":", 1)[0]


def _failure_host() -> str | None:
    """Bind cross-boot recovery to the originating local system installation."""
    try:
        identity = Path("/etc/machine-id").read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if _NONCE.fullmatch(identity) is None or identity == "0" * 32:
        return None
    bound_identity = f"agent-dispatch.scope-launch-failure/v1:{identity}"
    return hashlib.sha256(bound_identity.encode()).hexdigest()


def _same_receipt_origin(data: dict[str, Any]) -> bool:
    domain = _failure_domain()
    saved = data.get("domain")
    if saved == domain:
        return data.get("host") is None or data["host"] == _failure_host()
    current = _LINUX_DOMAIN.fullmatch(domain)
    previous = _LINUX_DOMAIN.fullmatch(saved) if isinstance(saved, str) else None
    if current is None or previous is None or current[1] == previous[1]:
        return False
    if current[2] != str(_INITIAL_PID_NS) or previous[2] != current[2]:
        return False
    host = _failure_host()
    return host is not None and data.get("host") == host


def record_launch_failure(task_file: Path, binding: dict[str, Any]) -> None:
    folder = _directory(task_file)
    _publish_scope_record(folder / _FAILED, {
        "binding": binding, "domain": _failure_domain(), "host": _failure_host(),
    }, staging=folder, prefix=".failed-")


def _publish_scope_record(
    path: Path, data: dict[str, Any], *, staging: Path, prefix: str,
) -> None:
    with tempfile.NamedTemporaryFile(dir=staging, prefix=prefix) as stream:
        stream.write(json.dumps(data).encode())
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, path)
    sync_scope_dir(path.parent)


def preparation_path(task_file: Path) -> Path:
    return task_file.parent.parent / f"{_PREPARING}{task_file.parent.name}.json"


def prepare_scope_directory(root: Path, task_file: Path, binding: dict[str, Any]) -> None:
    parent = task_file.parent.parent
    parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if parent.resolve(strict=True) != parent:
        raise ValueError("native script receipt directory is redirected")
    for path in (root, parent.parent):
        sync_scope_dir(path)
    if os.path.lexists(task_file.parent):
        raise FileExistsError("scope launch intent already exists")
    pid = os.getpid()
    birth = birth_identity(pid)
    _publish_scope_record(preparation_path(task_file), {
        "binding": binding.copy(), "domain": birth.rsplit(":", 1)[0], "host": _failure_host(),
        "pid": pid, "birth": birth,
    }, staging=parent.parent, prefix=".script-intent-")
    task_file.parent.mkdir(mode=0o700)


def clear_scope_preparation(task_file: Path, *, required: bool = False) -> None:
    marker = preparation_path(task_file)
    marker.unlink(missing_ok=not required)
    sync_scope_dir(marker.parent)


def abandoned_preparation(task_file: Path) -> dict[str, Any] | None:
    try:
        marker = _read_receipt(preparation_path(task_file))
        pid, birth, scope = marker.get("pid"), marker.get("birth"), marker.get("binding")
        if (
            type(pid) is not int or pid <= 0 or not isinstance(birth, str)
            or not isinstance(scope, dict) or marker.get("host") is None
            or marker.get("domain") != birth.rsplit(":", 1)[0] or not _same_receipt_origin(marker)
            or os.path.lexists(task_file.with_name("started.json"))
        ):
            return None
        if marker["domain"] != _failure_domain() or identity_state(pid, birth) in {
            "dead", "reused",
        }:
            return scope
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def failure_receipt_matches(path: Path, binding: dict[str, Any]) -> bool:
    try:
        data = _read_receipt(path)
        return (
            set(data) in ({"binding", "domain"}, {"binding", "domain", "host"})
            and data["binding"] == binding and _same_receipt_origin(data)
        )
    except (OSError, ValueError, RuntimeError):
        return False


def launch_failed(task_file: Path, binding: dict[str, Any]) -> bool:
    try:
        folder = _directory(task_file)
        return (
            not os.path.lexists(folder / "started.json")
            and failure_receipt_matches(folder / _FAILED, binding)
        )
    except (OSError, ValueError):
        return False


def prepare_worker(
    task_file: Path, binding: dict[str, Any], args: list[str], env: dict[str, str],
) -> list[str]:
    """Keep control metadata separate from the task-supplied argv and environment."""
    digest = hashlib.sha256(task_file.read_bytes()).hexdigest()
    if binding.get("task_sha256") != digest:
        raise ValueError("script payload changed after preparation")
    env["AGENT_DISPATCH_SCRIPT_SCOPE_BINDING"] = json.dumps(binding, sort_keys=True)
    return [sys.executable, "-IB", "-m", "agent_dispatch.script_scope_worker", "--", *args]


def sync_scope_dir(path: Path) -> None:
    if sys.platform != "linux":
        raise ValueError("native script receipt requires Linux")
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def enter_worker(args: list[str]) -> None:
    raw_binding = os.environ.pop("AGENT_DISPATCH_SCRIPT_SCOPE_BINDING")
    binding = json.loads(raw_binding)
    task_file = Path(os.environ["AGENT_DISPATCH_SCRIPT_TASK_FILE"])
    folder = _directory(task_file)
    pid = os.getpid()
    cgroup = _cgroup(pid)
    host = _failure_host()
    scope = f"agent-daemon-{folder.name}.scope"
    task_raw = task_file.read_bytes()
    if (
        host is None or not args or args[0] != "--" or len(args) < 2
        or not isinstance(binding, dict) or PurePosixPath(cgroup).name != scope
        or binding.get("scope") != scope
        or binding.get("task") != os.environ.get("AGENT_DISPATCH_SCRIPT_TASK_ID")
        or binding.get("worker") != os.environ.get("AGENT_DISPATCH_SCRIPT_WORKER_ID")
        or hashlib.sha256(task_raw).hexdigest() != binding.get("task_sha256")
    ):
        raise ValueError("script worker was not placed in its reservation-owned scope")
    body = json.dumps({
        "binding": binding, "pid": pid, "birth": birth_identity(pid), "cgroup": cgroup,
        "host": host, "cgroup_ns": _cgroup_namespace(), "cgroup_view": _cgroup_view(),
    })
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".started-") as stream:
        stream.write(body.encode())
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, folder / "started.json")
        sync_scope_dir(folder)
    from .spawn_script_body import _load_script_spec

    _, _, overlay, _ = _load_script_spec(json.loads(task_raw))
    child_env = dict(os.environ)
    child_env.update({key: value for key, value in overlay.items()
                      if not key.startswith("AGENT_DISPATCH_SCRIPT_")})
    os.execvpe(args[1], args[1:], child_env)  # noqa: S606 -- supervisor-bound task argv


if __name__ == "__main__":
    try:
        enter_worker(sys.argv[1:])
    except (KeyError, OSError, ValueError, RuntimeError):
        sys.exit(78)
