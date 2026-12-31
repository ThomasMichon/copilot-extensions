"""Far-side Session Host v2 registration: session dir, instance, claims, hints.

Layout, relative to ``realpath(expanduser("~"))``::

    .agent-bridge/session-hosts/v2/<sid>/      0700, owned by the user
        dir-token          32 lowercase hex characters, created once
        host.lock          per-session flock held by the live Host
        <launch_id>.claim  exclusive-create fence, never removed here
        <launch_id>.json   registration hint written by the Host

Every operation is relative to one descriptor held on the session dir, which
is reached component by component with ``O_DIRECTORY | O_NOFOLLOW``.

A registration hint is untrusted: it only tells the bridge where to attempt
the authenticated handshake. Rediscovery (``--list-registrations``) skips a
missing, unreadable, malformed or raced entry, which is never evidence that a
Host is gone. Launch admission (``--prepare-launch``) must not skip: it also
reports the launch ids of entries it could not read and whether every entry
name was listed and recognised (design sections 5.4 and 10.5). It also
refuses a session dir outside an allowlist of kernel-local filesystems with
``unsupported-filesystem``, before writing anything into it: across kernels,
``flock`` on ``host.lock`` cannot exclude a second Host (section 5.3). A
claim is created by linking a complete, fsynced temp file into place, so the
party whose link succeeds decides a launch's fate. These subcommands never
remove a file they did not create.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
import json
import os
import re
import secrets
import stat
import sys
from typing import NamedTuple, NoReturn

from .strict_json import StrictJsonError, strict_loads

if sys.platform == "win32":  # pragma: no cover - the v2 far side is POSIX-only
    raise ImportError("Session Host registration requires a POSIX far side")

VERSION = 2
REGISTRATION = "copilot-driver.host-registration"
REGISTRATION_LIST = "copilot-driver.host-registration-list"
PREPARE = "copilot-driver.host-prepare"
FENCE = "copilot-driver.host-fence"
IDENTITY = "copilot-driver.host-identity"
ERROR = "copilot-driver.host-registration-error"
COMMANDS = frozenset({"--prepare-launch", "--list-registrations", "--fence-launch", "--identity"})

MAX_ENTRY_BYTES = 4096
MAX_PID = 1 << 22
MAX_TICKS = (1 << 63) - 1
INITIAL_PIDNS = "pid:[4026531836]"
DIR_TOKEN = "dir-token"
HOST_LOCK = "host.lock"
TEMP_PREFIX = ".tmp-"
MAX_MOUNTINFO_BYTES = 1 << 20
# ``linux/magic.h`` values of the kernel-local types allowed to hold a session
# dir (design section 5.3). The ext4 driver serves ext2 and ext3 under one magic.
_LOCAL_MAGIC = {
    0xEF53: "ext4", 0x58465342: "xfs", 0x9123683E: "btrfs", 0x01021994: "tmpfs",
    0x794C7630: "overlay", 0x2FC12FC1: "zfs", 0xF2F52010: "f2fs",
}
LOCAL_FILESYSTEMS = frozenset({"ext2", "ext3", *_LOCAL_MAGIC.values()})
_MOUNTINFO = "/proc/self/mountinfo"

# The bridge's session-id grammar, capped so the session dir name stays well
# inside NAME_MAX.
_SID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}")
_HEX32 = re.compile(r"[0-9a-f]{32}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_PIDNS = re.compile(r"pid:\[[0-9]{1,20}\]")
_DIGITS = re.compile(r"[0-9]{1,19}")
_LAUNCH_ENTRY = re.compile(r"([0-9a-f]{32})\.(json|claim)")
_TEMP_ENTRY = re.compile(r"\.tmp-(?:[0-9a-f]{32}|dir-token)-[0-9a-f]{16}")
_DIR_OPEN = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_ENTRY_OPEN = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_TEMP_OPEN = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
# Shared ancestors only need to be the user's and not world-writable: v1 and
# common umasks leave them 0755 or 0775. ``v2`` and the session dir must be
# private, and the dir token identifies the session dir that was reached.
_PATH = ((".agent-bridge", 0o002), ("session-hosts", 0o002), ("v2", 0o077))
_HINT_KEYS = frozenset({
    "contract", "version", "session_id", "launch_id", "port",
    "host_pid", "host_start_ticks", "host_sid", "boot_id",
})
_HOST_CLAIM_KEYS = frozenset({
    "kind", "host_pid", "host_start_ticks", "host_sid", "boot_id", "pidns", "init_start",
})


class RegistrationError(Exception):
    """A value-free failure code for the far-side registration subcommands."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _int_in(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _str_match(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _read_bytes(path: str, limit: int) -> bytes | None:
    """At most ``limit`` bytes of ``path``, or ``None`` if it is unreadable."""
    try:
        with open(path, "rb") as handle:
            return handle.read(limit)
    except OSError:
        return None


def _read_text(path: str) -> str | None:
    data = _read_bytes(path, 256)
    try:
        return data.decode("ascii").strip() if data is not None else None
    except UnicodeDecodeError:
        return None


def _boot_id() -> str | None:
    text = _read_text("/proc/sys/kernel/random/boot_id")
    return text if _str_match(text, _UUID) else None


def _pidns() -> str | None:
    try:
        link = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    return link if _PIDNS.fullmatch(link) else None


def _init_start() -> int | None:
    # The command name may hold spaces, parentheses or non-ASCII bytes, so
    # fields are counted after its last ``)``. Field 22 (start ticks) is the
    # 20th field after the name.
    data = _read_bytes("/proc/1/stat", 4096)
    if data is None or b")" not in data:
        return None
    fields = data.rpartition(b")")[2].split()
    if len(fields) < 20:
        return None
    try:
        text = fields[19].decode("ascii")
    except UnicodeDecodeError:
        return None
    return int(text) if _DIGITS.fullmatch(text) else None


def _machine_id() -> str:
    text = _read_text("/etc/machine-id")
    return text if text is not None and _HEX32.fullmatch(text) else ""


def _read_entry(dirfd: int, name: str, limit: int = MAX_ENTRY_BYTES) -> bytes | None:
    """``name``'s bytes if it is a regular file of the user within ``limit``."""
    try:
        fd = os.open(name, _ENTRY_OPEN, dir_fd=dirfd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            return None
        chunks: list[bytes] = []
        total = 0
        while chunk := os.read(fd, limit + 1 - total):
            chunks.append(chunk)
            total += len(chunk)
            if total > limit:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_dir_token(dirfd: int) -> str | None:
    data = _read_entry(dirfd, DIR_TOKEN, limit=32)
    try:
        token = data.decode("ascii") if data is not None else None
    except UnicodeDecodeError:
        return None
    return token if _str_match(token, _HEX32) else None


def instance_check(dirfd: int | None) -> dict[str, object]:
    """The far-side instance, recomputed in this process (design section 5.1)."""
    return {
        "boot_id": _boot_id(),
        "pidns": _pidns(),
        "init_start": _init_start(),
        "dir_token": None if dirfd is None else _read_dir_token(dirfd),
        "machine_id": _machine_id(),
    }


def same_instance(current: Mapping[str, object], recorded: Mapping[str, object]) -> bool:
    """All of boot id, PID namespace, PID 1 start and dir token are equal."""
    for key, pattern in (("boot_id", _UUID), ("pidns", _PIDNS), ("dir_token", _HEX32)):
        if not _str_match(current.get(key), pattern) or current.get(key) != recorded.get(key):
            return False
    a, b = current.get("init_start", False), recorded.get("init_start", False)
    if a is None or b is None:
        return a is None and b is None
    return _int_in(a, 0, MAX_TICKS) and _int_in(b, 0, MAX_TICKS) and a == b


def instance_scope(instance: Mapping[str, object], *, private_pid_mode: bool) -> str:
    """``"start"`` only when PID 1 restarts with the instance; else ``"weak"``."""
    pidns = instance.get("pidns")
    start = (
        _int_in(instance.get("init_start"), 0, MAX_TICKS)
        and _str_match(pidns, _PIDNS) and pidns != INITIAL_PIDNS and private_pid_mode
    )
    return "start" if start else "weak"


def _statfs_magic(fd: int) -> int | None:
    """``fd``'s ``f_type`` from ``fstatfs(2)``, or ``None`` if it cannot be called."""
    try:
        import ctypes

        fstatfs = ctypes.CDLL(None, use_errno=True).fstatfs
    except (ImportError, OSError, AttributeError):
        return None
    fstatfs.argtypes = (ctypes.c_int, ctypes.c_void_p)
    fstatfs.restype = ctypes.c_int
    buffer = ctypes.create_string_buffer(1024)  # larger than any struct statfs
    if fstatfs(fd, buffer) != 0:
        return None
    # ``f_type`` leads struct statfs: a long, but an unsigned int on s390x.
    # Every magic is 32 bits; the mask undoes any sign extension.
    if os.uname().machine.startswith("s390"):
        return ctypes.c_uint32.from_buffer(buffer).value
    return ctypes.c_ulong.from_buffer(buffer).value & 0xFFFFFFFF


def _mount_type(fd: int) -> str | None:
    """The type of the mounts whose device is ``fd``'s, if mountinfo agrees on one."""
    info = os.fstat(fd)
    device = f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}"
    data = _read_bytes(_MOUNTINFO, MAX_MOUNTINFO_BYTES + 1)
    if data is None or len(data) > MAX_MOUNTINFO_BYTES:
        return None
    types: set[str] = set()
    for line in data.decode("utf-8", "replace").splitlines():
        # id parent major:minor root point options [optional...] - type source ...
        fields = line.split(" ")
        if len(fields) > 7 and fields[2] == device and "-" in fields[6:-1]:
            types.add(fields[fields.index("-", 6) + 1])
    return types.pop() if len(types) == 1 else None


def filesystem_type(fd: int) -> str | None:
    """``fd``'s filesystem type, or ``None`` if it cannot be read.

    ``fstatfs`` is authoritative. The mountinfo fallback misses a btrfs
    subvolume, whose ``st_dev`` is not its mount's, which then fails closed.
    """
    if sys.platform != "linux":
        return None
    magic = _statfs_magic(fd)
    if magic is not None:
        return _LOCAL_MAGIC.get(magic, f"magic:{magic:#x}")
    return _mount_type(fd)


def local_filesystem(fd: int) -> bool:
    """``fd`` is on a filesystem whose ``flock`` excludes every Host that sees it.

    A network filesystem can be shared by several kernels, and a ``nolock``
    mount takes ``flock`` per client, so it cannot hold the session lock
    (design section 5.3). Unknown or unreadable types are refused too.
    """
    return filesystem_type(fd) in LOCAL_FILESYSTEMS


def _check_dir(fd: int, mask: int) -> None:
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & mask:
        raise RegistrationError("unsafe-directory")


def _open_child(parent: int, name: str, *, create: bool, mask: int) -> int | None:
    if create:
        with suppress(FileExistsError):
            os.mkdir(name, 0o700, dir_fd=parent)
    try:
        fd = os.open(name, _DIR_OPEN, dir_fd=parent)
    except FileNotFoundError:
        if create:
            raise RegistrationError("unsafe-directory") from None
        return None
    except OSError:
        raise RegistrationError("unsafe-directory") from None
    try:
        _check_dir(fd, mask)
    except BaseException:
        os.close(fd)
        raise
    return fd


@contextmanager
def session_dir(session_id: str, *, create: bool) -> Iterator[int | None]:
    """A checked descriptor on the session dir, or ``None`` if it is absent."""
    if not _str_match(session_id, _SID):
        raise RegistrationError("bad-session")
    home = os.path.realpath(os.path.expanduser("~"))
    try:
        fd: int | None = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        raise RegistrationError("home-unavailable") from None
    try:
        for name, mask in (*_PATH, (session_id, 0o077)):
            assert fd is not None
            child = _open_child(fd, name, create=create, mask=mask)
            os.close(fd)
            fd = child
            if fd is None:
                break
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def _sync_dir(dirfd: int) -> None:
    # Durability across a crash is not needed for correctness: a crash
    # changes the boot id, so nothing recorded before it is the same instance.
    with suppress(OSError):
        os.fsync(dirfd)


def _write_temp(dirfd: int, tag: str, data: bytes) -> tuple[str, int]:
    temp = f"{TEMP_PREFIX}{tag}-{secrets.token_hex(8)}"
    fd = os.open(temp, _TEMP_OPEN, 0o600, dir_fd=dirfd)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        with suppress(OSError):
            os.unlink(temp, dir_fd=dirfd)
        raise
    return temp, fd


def _link_new(dirfd: int, name: str, data: bytes, tag: str) -> bool:
    """Create ``name`` holding ``data`` only if it does not exist yet.

    ``link()`` never replaces an entry. Its result is decided by the temp
    file's link count, because a retransmitted NFS ``link()`` can report
    ``EEXIST`` after it succeeded.
    """
    temp, fd = _write_temp(dirfd, tag, data)
    try:
        try:
            os.link(temp, name, src_dir_fd=dirfd, dst_dir_fd=dirfd, follow_symlinks=False)
        except OSError as error:
            if os.fstat(fd).st_nlink != 2 and not isinstance(error, FileExistsError):
                raise
        created = os.fstat(fd).st_nlink == 2
    finally:
        os.close(fd)
        with suppress(OSError):
            os.unlink(temp, dir_fd=dirfd)
    if created:
        _sync_dir(dirfd)
    return created


def _encode(value: Mapping[str, object]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def parse_claim(data: bytes | None) -> dict[str, object] | None:
    """A claim body: a ``fence`` with its token or a ``host`` with its identity."""
    try:
        value = strict_loads(data) if data is not None else None
    except StrictJsonError:
        return None
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "fence":
        valid = set(value) == {"kind", "token"} and _str_match(value["token"], _HEX32)
    else:
        valid = (
            value.get("kind") == "host" and set(value) == _HOST_CLAIM_KEYS
            and _int_in(value["host_pid"], 2, MAX_PID)
            and _int_in(value["host_start_ticks"], 0, MAX_TICKS)
            and _int_in(value["host_sid"], 2, MAX_PID)
            and _str_match(value["boot_id"], _UUID) and _str_match(value["pidns"], _PIDNS)
            and (value["init_start"] is None or _int_in(value["init_start"], 0, MAX_TICKS))
        )
    return value if valid else None


def create_claim(dirfd: int, launch_id: str, body: Mapping[str, object]) -> bool:
    """Exclusively create ``<launch_id>.claim``; ``True`` if this call created it."""
    data = _encode(body)
    if not _str_match(launch_id, _HEX32) or parse_claim(data) is None:
        raise RegistrationError("bad-claim")
    return _link_new(dirfd, f"{launch_id}.claim", data, launch_id)


def parse_registration(
    data: bytes | None, *, session_id: str, launch_id: str,
) -> dict[str, object] | None:
    """A registration hint for ``session_id`` and ``launch_id``, else ``None``."""
    try:
        value = strict_loads(data) if data is not None else None
    except StrictJsonError:
        return None
    if not isinstance(value, dict) or set(value) != _HINT_KEYS:
        return None
    valid = (
        value["contract"] == REGISTRATION and _int_in(value["version"], VERSION, VERSION)
        and _str_match(value["session_id"], _SID) and value["session_id"] == session_id
        and _str_match(value["launch_id"], _HEX32) and value["launch_id"] == launch_id
        and _int_in(value["port"], 1, 65535)
        and _int_in(value["host_pid"], 2, MAX_PID)
        and _int_in(value["host_start_ticks"], 0, MAX_TICKS)
        and _int_in(value["host_sid"], 2, MAX_PID)
        and _str_match(value["boot_id"], _UUID)
    )
    return value if valid else None


def write_registration(
    dirfd: int, *, session_id: str, launch_id: str, port: int,
    host_pid: int, host_start_ticks: int, host_sid: int, boot_id: str,
) -> None:
    """Atomically publish ``<launch_id>.json`` (temp file, fsync, rename)."""
    data = _encode({
        "contract": REGISTRATION, "version": VERSION, "session_id": session_id,
        "launch_id": launch_id, "port": port, "host_pid": host_pid,
        "host_start_ticks": host_start_ticks, "host_sid": host_sid, "boot_id": boot_id,
    })
    if parse_registration(data, session_id=session_id, launch_id=launch_id) is None:
        raise RegistrationError("bad-registration")
    temp, fd = _write_temp(dirfd, launch_id, data)
    os.close(fd)
    try:
        os.rename(temp, f"{launch_id}.json", src_dir_fd=dirfd, dst_dir_fd=dirfd)
    except BaseException:
        with suppress(OSError):
            os.unlink(temp, dir_fd=dirfd)
        raise
    _sync_dir(dirfd)


def remove_launch_files(dirfd: int, launch_id: str) -> None:
    """Remove a drained launch's hint, then its claim (design section 7.1)."""
    if not _str_match(launch_id, _HEX32):
        raise RegistrationError("bad-launch")
    for name in (f"{launch_id}.json", f"{launch_id}.claim"):
        with suppress(FileNotFoundError):
            os.unlink(name, dir_fd=dirfd)
    _sync_dir(dirfd)


class Scan(NamedTuple):
    """One pass over a session dir (design section 5.4)."""

    hints: list[dict[str, object]]
    claims: list[dict[str, object]]
    # Launch ids whose ``.json`` or ``.claim`` was listed but not readable.
    unreadable: list[str]
    # Every entry name was listed and is a launch entry or a reserved file.
    complete: bool


def scan(dirfd: int, session_id: str) -> Scan:
    """Every valid hint and claim, plus what could not be read or recognised."""
    hints: list[dict[str, object]] = []
    claims: list[dict[str, object]] = []
    unreadable: set[str] = set()
    try:
        names = sorted(os.listdir(dirfd))
    except OSError:
        return Scan([], [], [], False)
    complete = True
    for name in names:
        match = _LAUNCH_ENTRY.fullmatch(name)
        if match is None:
            if name not in (DIR_TOKEN, HOST_LOCK) and not _TEMP_ENTRY.fullmatch(name):
                complete = False
            continue
        stem, suffix = match.groups()
        if suffix == "json":
            hint = parse_registration(
                _read_entry(dirfd, name), session_id=session_id, launch_id=stem,
            )
            if hint is not None:
                hints.append(hint)
                continue
        else:
            body = parse_claim(_read_entry(dirfd, name))
            if body is not None:
                claims.append({"launch_id": stem, "body": body})
                continue
        unreadable.add(stem)
    return Scan(hints, claims, sorted(unreadable), complete)


def prepare_launch(session_id: str) -> dict[str, object]:
    with session_dir(session_id, create=True) as dirfd:
        assert dirfd is not None
        # Before the dir token or anything else is written (design section 5.3).
        if not local_filesystem(dirfd):
            raise RegistrationError("unsupported-filesystem")
        if _read_dir_token(dirfd) is None:
            _link_new(dirfd, DIR_TOKEN, secrets.token_hex(16).encode("ascii"), "dir-token")
        instance = instance_check(dirfd)
        if any(instance[key] is None for key in ("boot_id", "pidns", "dir_token")):
            raise RegistrationError("instance-unreadable")
        found = scan(dirfd, session_id)
    return {
        "contract": PREPARE, "version": VERSION, "uid": os.geteuid(),
        "instance": instance, "hints": found.hints, "claims": found.claims,
        "unreadable": found.unreadable, "complete": found.complete,
    }


def _host_claim_confirmed_dead(claim: Mapping[str, object], instance: Mapping[str, object]) -> bool:
    if claim["pidns"] != instance["pidns"] or instance["init_start"] is None or claim["init_start"] != instance["init_start"]:
        return False
    try:
        with open(f"/proc/{claim['host_pid']}/stat", "rb") as handle:
            data = handle.read(4096)
    except (FileNotFoundError, ProcessLookupError):
        return True
    except OSError:
        return False
    fields = data.rpartition(b")")[2].split()
    if len(fields) < 20 or not fields[19].isdigit():
        return False
    return fields[0] in (b"Z", b"X", b"x") or int(fields[19]) != claim["host_start_ticks"]


def list_registrations(session_id: str, *, require_complete: bool = False) -> dict[str, object]:
    with session_dir(session_id, create=False) as dirfd:
        instance = instance_check(dirfd)
        found = scan(dirfd, session_id) if dirfd is not None else Scan([], [], [], True)
    if require_complete:
        if instance["boot_id"] is None or instance["pidns"] is None:
            raise RegistrationError("instance-unreadable")
        if not found.complete or found.unreadable:
            raise RegistrationError("bad-registration")
        published = {entry["launch_id"]: entry for entry in found.hints}
        for claim in found.claims:
            body = claim["body"]
            if not isinstance(body, dict) or body["kind"] != "host" or body["boot_id"] != instance["boot_id"]:
                continue
            hint = published.get(claim["launch_id"])
            if hint is None and _host_claim_confirmed_dead(body, instance):
                continue
            if (
                hint is None or any(body[key] != instance[key] for key in ("pidns", "init_start"))
                or any(hint[key] != body[key] for key in ("boot_id", "host_pid", "host_start_ticks", "host_sid"))
            ):
                raise RegistrationError("bad-registration")
    # Rediscovery skips what it cannot read (design section 5.4).
    return {
        "contract": REGISTRATION_LIST, "version": VERSION,
        "instance": instance, "hints": found.hints, "claims": found.claims,
    }


def fence_launch(
    session_id: str, launch_id: str, token: str, recorded: Mapping[str, object],
) -> dict[str, object]:
    """Claim ``launch_id`` for the bridge if the session dir is ``recorded``'s.

    ``fenced``: this call created the claim, or it already holds this token.
    ``claimed``: another body holds it. ``unknown``: anything else. The claim
    can still exist then (a check after a successful link failed), so the
    bridge retries with the same token, which answers ``fenced``.
    """
    result, instance = "unknown", None
    fence = {"kind": "fence", "token": token}
    try:
        with session_dir(session_id, create=False) as dirfd:
            instance = instance_check(dirfd)
            if dirfd is not None and same_instance(instance, recorded):
                if create_claim(dirfd, launch_id, fence):
                    result = "fenced"
                else:
                    held = parse_claim(_read_entry(dirfd, f"{launch_id}.claim"))
                    result = "fenced" if held == fence else "claimed"
    except (OSError, RegistrationError):
        result = "unknown"
    return {"contract": FENCE, "version": VERSION, "result": result, "instance": instance}


def identity() -> dict[str, object]:
    return {
        "contract": IDENTITY, "version": VERSION,
        "boot_id": _boot_id(), "machine_id": _machine_id(),
    }


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise RegistrationError("bad-arguments")


def _matching(pattern: re.Pattern[str]) -> Callable[[str], str]:
    def parse(text: str) -> str:
        if not pattern.fullmatch(text):
            raise ValueError("invalid")
        return text
    return parse


def _init_start_arg(text: str) -> int | None:
    if text == "none":
        return None
    if not _DIGITS.fullmatch(text):
        raise ValueError("invalid")
    return int(text)


def _dispatch(argv: list[str]) -> dict[str, object]:
    command = argv[0] if argv else ""
    if command not in COMMANDS:
        raise RegistrationError("bad-arguments")
    # argparse keeps the last of a repeated option; refuse instead.
    flags = [arg.partition("=")[0] for arg in argv[1:] if arg.startswith("-")]
    if len(flags) != len(set(flags)):
        raise RegistrationError("bad-arguments")
    parser = _Parser(add_help=False, allow_abbrev=False)
    if command != "--identity":
        parser.add_argument("--session", required=True, type=_matching(_SID))
    if command == "--list-registrations":
        parser.add_argument("--require-complete", action="store_true")
    if command == "--fence-launch":
        for flag, pattern in (
            ("--launch-id", _HEX32), ("--token", _HEX32), ("--boot-id", _UUID),
            ("--pidns", _PIDNS), ("--dir-token", _HEX32),
        ):
            parser.add_argument(flag, required=True, type=_matching(pattern))
        parser.add_argument("--init-start", required=True, type=_init_start_arg)
    args = parser.parse_args(argv[1:])
    if command == "--identity":
        return identity()
    if command == "--prepare-launch":
        return prepare_launch(args.session)
    if command == "--list-registrations":
        return list_registrations(args.session, require_complete=args.require_complete)
    recorded = {
        "boot_id": args.boot_id, "pidns": args.pidns,
        "init_start": args.init_start, "dir_token": args.dir_token,
    }
    return fence_launch(args.session, args.launch_id, args.token, recorded)


def main(argv: Sequence[str]) -> int:
    """Run one subcommand; print one JSON line; return 0, or 2 with an error code."""
    try:
        reply, status = _dispatch(list(argv)), 0
    except RegistrationError as error:
        reply, status = {"contract": ERROR, "version": VERSION, "error": error.code}, 2
    except OSError:
        reply, status = {"contract": ERROR, "version": VERSION, "error": "io-error"}, 2
    sys.stdout.write(json.dumps(reply, sort_keys=True, separators=(",", ":")) + "\n")
    sys.stdout.flush()
    return status
