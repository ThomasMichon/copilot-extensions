"""Transactional publication for the constant persistent ``<root>/marketplace`` directory.

Upgrade & rollback contract (mixed-version safety):
    Root ``promoted-footprint.json`` continues publishing ``marketplace_dir`` at
    ``generations/<id>/marketplace`` so incumbent Managers and older bridge/CLI
    readers (which require ``marketplace_dir`` under ``generation_dir``) validate
    and upgrade from this footprint without failure. Simultaneously, this module
    publishes the constant ordinary directory ``<root>/marketplace`` and root
    ``promoted-footprint.json`` declares ``"persistent_marketplace_dir": "marketplace"``,
    which upgraded readers prefer so worktree ``settings.local.json`` overlays
    never go stale across generation pruning. Rolling back to an older footprint
    without ``persistent_marketplace_dir`` falls back cleanly to ``marketplace_dir``.
"""

from __future__ import annotations

import ctypes
import errno
import os
import platform
import shutil
import stat
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

_TOOLS_DIR = Path(__file__).resolve().parent
if str(_TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(_TOOLS_DIR))

import _local_promoted_footprint_fs as _fs
import prepare_runtime_source as preparation
from source_preparation_process import procutil_module

LocalPromotionError = _fs.LocalPromotionError

MARKETPLACE_DIR = "marketplace"
MARKETPLACE_MANIFEST_NAME = "marketplace-manifest.json"
_MARKETPLACE_JSON_REL = (
    ".github/plugin/marketplace.json",
    ".claude-plugin/marketplace.json",
)
_AT_FDCWD = -100
_RENAME_EXCHANGE = 2
_RENAMEAT2_SYSCALLS: dict[str, int] = {
    "x86_64": 316,
    "aarch64": 276,
    "arm64": 276,
    "i686": 353,
    "i386": 353,
    "armv7l": 382,
    "riscv64": 276,
    "ppc64le": 357,
    "s390x": 349,
}
_EXCHANGE_FALLBACK_ERRNOS = frozenset({
    errno.ENOSYS,
    errno.EINVAL,
    errno.ENOTSUP,
    getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    errno.EXDEV,
})
_LIBC: ctypes.CDLL | None = None
_LIBC_LOADED = False


def _load_libc() -> ctypes.CDLL | None:
    global _LIBC, _LIBC_LOADED
    if not _LIBC_LOADED:
        _LIBC_LOADED = True
        try:
            _LIBC = ctypes.CDLL("libc.so.6", use_errno=True)
        except OSError:
            _LIBC = None
    return _LIBC


def _exchange_directories(first: Path, second: Path) -> bool:
    """Atomically exchange two existing directories on Linux via ``renameat2(RENAME_EXCHANGE)``.

    Returns ``True`` when the atomic kernel exchange succeeded, or ``False`` when
    the platform/filesystem does not support ``RENAME_EXCHANGE`` and the caller
    should use the in-place sync fallback.
    """
    if not sys.platform.startswith("linux"):
        return False
    sys_no = _RENAMEAT2_SYSCALLS.get(platform.machine())
    if sys_no is None:
        return False
    libc = _load_libc()
    if libc is None:
        return False
    ctypes.set_errno(0)
    rc = libc.syscall(
        sys_no,
        _AT_FDCWD,
        os.fsencode(first),
        _AT_FDCWD,
        os.fsencode(second),
        _RENAME_EXCHANGE,
    )
    if rc == 0:
        return True
    err = ctypes.get_errno()
    if err in _EXCHANGE_FALLBACK_ERRNOS:
        return False
    raise OSError(err, os.strerror(err), str(first), None, str(second))


_SDDL_OWNER_DACL_INFO = 0x5  # OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
_SDDL_PROTECTED_DACL_INFO = 0x80000004  # PROTECTED_DACL_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
_SDDL_PROTECTED_OWNER_DACL_INFO = 0x80000005  # OWNER | DACL | PROTECTED_DACL
_WIN_FILE_RW_MASK = 0x0012019F  # FILE_GENERIC_READ (0x00120089) | FILE_GENERIC_WRITE (0x00120116)


def _sddl_has_explicit_user_access(
    sddl: str, user_sid: str, *, directory: bool,
) -> bool:
    """Return True when *sddl* pins owner to *user_sid* and grants explicit allow access.

    Legacy Windows directories hardened with ``OWNER RIGHTS`` (``OW`` / ``S-1-3-4``)
    instead of an explicit ``TokenUser`` ACE fail under S4U scheduled tasks, where
    ``TokenOwner`` defaults to ``BUILTIN\\Administrators`` (deny-only in non-elevated
    UAC-filtered tokens). Requiring an explicit allow ACE for ``user_sid`` (with
    ``OI`` and ``CI`` inheritance flags on directories, and without ``IO``
    inherit-only) detects and repairs that trap.
    """
    if not sddl or not user_sid:
        return False
    owner_idx = sddl.find("O:")
    if owner_idx < 0:
        return False
    owner_start = owner_idx + 2
    owner_end = len(sddl)
    for marker in ("G:", "D:", "S:"):
        pos = sddl.find(marker, owner_start)
        if pos >= 0 and pos < owner_end:
            owner_end = pos
    if sddl[owner_start:owner_end] != user_sid:
        return False

    dacl_idx = sddl.find("D:")
    if dacl_idx < 0:
        return False
    dacl_start = dacl_idx + 2
    sacl_idx = sddl.find("S:", dacl_start)
    dacl_text = sddl[dacl_start:sacl_idx] if sacl_idx >= 0 else sddl[dacl_start:]

    has_allow = False
    pos = 0
    while True:
        open_idx = dacl_text.find("(", pos)
        if open_idx < 0:
            break
        close_idx = dacl_text.find(")", open_idx + 1)
        if close_idx < 0:
            break
        pos = close_idx + 1
        parts = dacl_text[open_idx + 1:close_idx].split(";")
        if len(parts) != 6:
            continue
        ace_type, ace_flags, rights, _, _, trustee = parts
        if trustee != user_sid:
            continue
        if ace_type in ("D", "OD"):
            return False
        if ace_type != "A" or "IO" in ace_flags:
            continue
        if directory and ("OI" not in ace_flags or "CI" not in ace_flags):
            continue
        if _sddl_rights_grant_access(rights):
            has_allow = True
    return has_allow


def _sddl_rights_grant_access(rights: str) -> bool:
    if not rights:
        return False
    if rights.startswith(("0x", "0X")):
        try:
            return (int(rights, 16) & _WIN_FILE_RW_MASK) == _WIN_FILE_RW_MASK
        except ValueError:
            return False
    return "FA" in rights or "GA" in rights or ("FR" in rights and "FW" in rights)


def _read_windows_sddl(path: Path) -> str:
    if sys.platform != "win32":
        return ""
    from ctypes import wintypes

    _fs.ordinary(path)
    owner_mod = procutil_module("_daemon_instance_owner")
    advapi, kernel = owner_mod._apis()
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    descriptor = ctypes.c_void_p()
    err = advapi.GetNamedSecurityInfoW(
        str(path), 1, _SDDL_OWNER_DACL_INFO,
        None, None, None, None, ctypes.byref(descriptor),
    )
    if err:
        raise ctypes.WinError(err)
    sddl_ptr = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, _SDDL_OWNER_DACL_INFO, ctypes.byref(sddl_ptr), None,
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return sddl_ptr.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(sddl_ptr, ctypes.c_void_p))
    finally:
        kernel.LocalFree(descriptor)


def _windows_file_has_explicit_user_access(path: Path, user_sid: str) -> bool:
    if sys.platform != "win32":
        return True
    try:
        return _sddl_has_explicit_user_access(
            _read_windows_sddl(path), user_sid, directory=False,
        )
    except OSError:
        return False


def _ensure_windows_explicit_user_dir_acl(directory: Path) -> bool:
    """Repair a legacy Windows directory DACL lacking explicit ``TokenUser`` access.

    Returns ``True`` when the directory's owner/DACL was updated, ``False`` when
    it already satisfied explicit-user access or on non-Windows platforms.
    """
    if sys.platform != "win32" or not os.path.lexists(directory):
        return False
    from ctypes import wintypes

    _fs.ordinary(directory)
    owner_mod = procutil_module("_daemon_instance_owner")
    user_sid = owner_mod._current_sids(os.getpid())[0]
    sddl = _read_windows_sddl(directory)
    if _sddl_has_explicit_user_access(sddl, user_sid, directory=True):
        return False

    advapi, kernel = owner_mod._apis()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorOwner.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD

    canonical = (
        f"O:{user_sid}D:P(A;OICI;FA;;;SY)"
        f"(A;OICI;FA;;;BA)(A;OICI;FA;;;{user_sid})"
    )
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        canonical, 1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        owner_ptr = ctypes.c_void_p()
        owner_defaulted = wintypes.BOOL()
        dacl_present = wintypes.BOOL()
        dacl_ptr = ctypes.c_void_p()
        dacl_defaulted = wintypes.BOOL()
        if not advapi.GetSecurityDescriptorOwner(
            descriptor, ctypes.byref(owner_ptr), ctypes.byref(owner_defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(dacl_present),
            ctypes.byref(dacl_ptr), ctypes.byref(dacl_defaulted),
        ) or not dacl_present.value:
            raise ctypes.WinError(ctypes.get_last_error())

        # Try setting both owner (pinned to TokenUser) and protected DACL; fall back
        # to DACL-only if a non-elevated caller lacks WRITE_OWNER on an existing dir.
        err = advapi.SetNamedSecurityInfoW(
            str(directory), 1, _SDDL_PROTECTED_OWNER_DACL_INFO,
            owner_ptr, None, dacl_ptr, None,
        )
        if err == 5:
            err = advapi.SetNamedSecurityInfoW(
                str(directory), 1, _SDDL_PROTECTED_DACL_INFO,
                None, None, dacl_ptr, None,
            )
        if err:
            raise ctypes.WinError(err)
        return True
    finally:
        kernel.LocalFree(descriptor)


def _win_acl_receipt_path(target: Path) -> Path:
    return target.parent / f".{target.name}.win-acl-v1"


def _win_acl_receipt_token(target: Path, user_sid: str) -> str:
    import hashlib

    manifest = target / _fs.MANIFEST_NAME
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest() if os.path.lexists(manifest) else ""
    return f"{user_sid}:{digest}\n"


def repair_windows_footprint_acls(target: Path, *, deadline: float) -> bool:
    """Repair legacy Windows ACLs on an existing unchanged promoted footprint.

    Inspects the root, every ordinary mirrored directory (including nested
    subdirectories so a legacy protected descendant cannot hide behind healthy
    ancestors), and the top-level manifests/catalogs. Also gates skipping a
    full-tree file scan on a sibling completion receipt written only after a
    complete repair/verification pass succeeds, so an interrupted repair always
    retries on the next same-commit invocation.
    """
    if sys.platform != "win32" or not os.path.lexists(target):
        return False
    owner_mod = procutil_module("_daemon_instance_owner")
    user_sid = owner_mod._current_sids(os.getpid())[0]

    top_dirs = [target, *(target / d for d in ("apps", "source", "wheels", MARKETPLACE_DIR))]
    check_files = [
        target / _fs.MANIFEST_NAME,
        target / _fs.INSTALL_SOURCE_NAME,
        target / MARKETPLACE_MANIFEST_NAME,
        *(target / MARKETPLACE_DIR / rel for rel in _MARKETPLACE_JSON_REL),
    ]
    receipt_path = _win_acl_receipt_path(target)
    expected_token = _win_acl_receipt_token(target, user_sid)
    receipt_matches = False
    if os.path.lexists(receipt_path):
        try:
            _fs.ordinary(receipt_path)
            receipt_matches = receipt_path.read_text(encoding="utf-8") == expected_token
        except (OSError, LocalPromotionError):
            receipt_matches = False

    needs_repair = not receipt_matches
    if not needs_repair:
        for d in top_dirs:
            if not os.path.lexists(d):
                continue
            _fs.ordinary(d)
            if not stat.S_ISDIR(d.lstat().st_mode):
                continue
            if not _sddl_has_explicit_user_access(_read_windows_sddl(d), user_sid, directory=True):
                needs_repair = True
                break
            if d is target:
                continue
            for root_str, dirnames, _ in os.walk(d, followlinks=False):
                preparation._remaining(deadline)
                current = Path(root_str)
                for dirname in dirnames:
                    sub = current / dirname
                    _fs.ordinary(sub)
                    if stat.S_ISDIR(sub.lstat().st_mode) and not _sddl_has_explicit_user_access(
                        _read_windows_sddl(sub), user_sid, directory=True,
                    ):
                        needs_repair = True
                        break
                if needs_repair:
                    break
            if needs_repair:
                break
    if not needs_repair:
        for f in check_files:
            if os.path.lexists(f):
                _fs.ordinary(f)
                if stat.S_ISREG(f.lstat().st_mode) and not _windows_file_has_explicit_user_access(
                    f, user_sid,
                ):
                    needs_repair = True
                    break
    if not needs_repair:
        return False

    repaired = False
    with _fs.hold_footprint_lease(target, exclusive=True, deadline=deadline):
        # Invalidate any prior completion receipt before mutating ACLs so an
        # interruption after repairing directories cannot skip remaining files on retry.
        if os.path.lexists(receipt_path):
            _fs.ordinary(receipt_path)
            _unlink_file_with_retry(receipt_path, deadline=deadline)
        if _ensure_windows_explicit_user_dir_acl(target):
            repaired = True
        for d in top_dirs[1:]:
            if not os.path.lexists(d):
                continue
            _fs.ordinary(d)
            if not stat.S_ISDIR(d.lstat().st_mode):
                continue
            if _ensure_windows_explicit_user_dir_acl(d):
                repaired = True
            for root_str, dirnames, filenames in os.walk(d, followlinks=False):
                preparation._remaining(deadline)
                current = Path(root_str)
                for dirname in dirnames:
                    sub = current / dirname
                    _fs.ordinary(sub)
                    if stat.S_ISDIR(sub.lstat().st_mode) and _ensure_windows_explicit_user_dir_acl(sub):
                        repaired = True
                for filename in filenames:
                    entry = current / filename
                    _fs.ordinary(entry)
                    if stat.S_ISREG(entry.lstat().st_mode) and not _windows_file_has_explicit_user_access(
                        entry, user_sid,
                    ):
                        _write_file_atomic(entry, entry.read_bytes(), mode=0o600, deadline=deadline)
                        repaired = True
        for f in check_files[:3]:
            if os.path.lexists(f):
                _fs.ordinary(f)
                if stat.S_ISREG(f.lstat().st_mode) and not _windows_file_has_explicit_user_access(
                    f, user_sid,
                ):
                    _write_file_atomic(f, f.read_bytes(), mode=0o600, deadline=deadline)
                    repaired = True
        _write_file_atomic(
            receipt_path, _win_acl_receipt_token(target, user_sid).encode("utf-8"),
            mode=0o600, deadline=deadline,
        )
    return repaired


def _write_temp_bytes(path: Path, data: bytes, *, mode: int = 0o600) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    if os.name == "nt":
        # Pin Owner and explicit allow ACE to TokenUser so S4U scheduled tasks
        # (whose default TokenOwner is BUILTIN\Administrators) never produce files
        # unreadable to non-elevated UAC-filtered processes.
        fd = procutil_module("_daemon_instance_owner").open_private(path, flags, 0o600)
    else:
        fd = os.open(path, flags, mode)
    try:
        with os.fdopen(fd, "wb") as stream:
            fd = -1
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_WIN_REPLACE_RETRY_ERRORS = frozenset({5, 32})  # ERROR_ACCESS_DENIED / ERROR_SHARING_VIOLATION


def _replace_file_with_retry(src: Path, dst: Path, *, deadline: float | None = None) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows sharing violations."""
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            os.replace(src, dst)
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or time.monotonic() >= retry_until
            ):
                raise
            time.sleep(min(delay, max(0.0, retry_until - time.monotonic())))
            delay = min(delay * 2.0, 0.05)


def _unlink_file_with_retry(path: Path, *, deadline: float | None = None) -> None:
    retry_until = time.monotonic() + 2.0
    if deadline is not None:
        retry_until = min(retry_until, deadline)
    delay = 0.005
    while True:
        try:
            path.unlink(missing_ok=True)
            return
        except PermissionError as exc:
            if (
                os.name != "nt"
                or getattr(exc, "winerror", None) not in _WIN_REPLACE_RETRY_ERRORS
                or time.monotonic() >= retry_until
            ):
                raise
            time.sleep(min(delay, max(0.0, retry_until - time.monotonic())))
            delay = min(delay * 2.0, 0.05)


def _write_file_atomic(
    target: Path, data: bytes, *, mode: int = 0o600, deadline: float | None = None,
) -> None:
    preparation._private_output_directory(target.parent)
    tmp = target.parent / f".{target.name}.{uuid.uuid4().hex[:12]}.tmp"
    _write_temp_bytes(tmp, data, mode=0o600)
    try:
        if os.name != "nt":
            os.chmod(tmp, mode)
        _replace_file_with_retry(tmp, target, deadline=deadline)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


_ROLLBACK_MIN_BUDGET_SECONDS = 30.0


def _reconcile_entry_type(dst_root: Path, rel_posix: str) -> None:
    """Clear conflicting file/dir types along ``rel_posix`` inside ``dst_root`` before writing a file."""
    parts = Path(rel_posix).parts
    current = dst_root
    for part in parts[:-1]:
        current = current / part
        if os.path.lexists(current):
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
                current.unlink()
    target = dst_root / rel_posix
    if os.path.lexists(target):
        info = target.lstat()
        if stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode):
            shutil.rmtree(target)


_PLUGIN_MANIFEST_SUFFIXES = (
    "/plugin.json",
    "/.github/plugin/plugin.json",
    "/.claude-plugin/plugin.json",
)


def _is_plugin_manifest(rel_posix: str) -> bool:
    return rel_posix == "plugin.json" or rel_posix.endswith(_PLUGIN_MANIFEST_SUFFIXES)


def _sync_directory_in_place(src: Path, dst: Path, *, deadline: float) -> None:
    """Sync ``src`` into existing directory ``dst`` without ever removing ``dst``.

    Writes plugin payload files first via per-file atomic ``os.replace``, updates
    ``plugin.json`` manifests second, updates ``marketplace.json`` catalogs last,
    and prunes obsolete files/directories afterward so concurrent readers always
    see an existing directory, complete manifests, and all referenced payloads.
    """
    preparation._private_output_directory(dst)
    win_user_sid: str | None = None
    repaired_acl = False
    if os.name == "nt":
        win_user_sid = procutil_module("_daemon_instance_owner")._current_sids(os.getpid())[0]
        repaired_acl = _ensure_windows_explicit_user_dir_acl(dst)
    payload_files: list[str] = []
    plugin_manifests: list[str] = []
    catalog_files: list[str] = []
    src_dirs: set[str] = set()
    for root_str, dirnames, filenames in os.walk(src, followlinks=False):
        preparation._remaining(deadline)
        current = Path(root_str)
        for dirname in dirnames:
            src_dirs.add((current / dirname).relative_to(src).as_posix())
        for filename in filenames:
            rel = (current / filename).relative_to(src).as_posix()
            if rel in _MARKETPLACE_JSON_REL:
                catalog_files.append(rel)
            elif _is_plugin_manifest(rel):
                plugin_manifests.append(rel)
            else:
                payload_files.append(rel)

    if sys.platform == "win32":
        for rel_dir in sorted(src_dirs):
            preparation._remaining(deadline)
            candidate_dir = dst / rel_dir
            if os.path.lexists(candidate_dir):
                _fs.ordinary(candidate_dir)
                if stat.S_ISDIR(candidate_dir.lstat().st_mode):
                    if _ensure_windows_explicit_user_dir_acl(candidate_dir):
                        repaired_acl = True

    expected_files = set(payload_files) | set(plugin_manifests) | set(catalog_files)
    for rel in (*sorted(payload_files), *sorted(plugin_manifests), *sorted(catalog_files)):
        preparation._remaining(deadline)
        src_file = src / rel
        dst_file = dst / rel
        _reconcile_entry_type(dst, rel)
        mode = stat.S_IMODE(src_file.lstat().st_mode) if os.name != "nt" else 0o600
        src_bytes = src_file.read_bytes()
        if os.path.lexists(dst_file):
            dst_info = dst_file.lstat()
            if (
                stat.S_ISREG(dst_info.st_mode)
                and not stat.S_ISLNK(dst_info.st_mode)
                and dst_info.st_size == len(src_bytes)
            ):
                try:
                    if dst_file.read_bytes() == src_bytes:
                        acl_ok = (
                            win_user_sid is None
                            or (
                                not repaired_acl
                                and rel not in _MARKETPLACE_JSON_REL
                                and not _is_plugin_manifest(rel)
                            )
                            or _windows_file_has_explicit_user_access(dst_file, win_user_sid)
                        )
                        if acl_ok:
                            if os.name != "nt" and stat.S_IMODE(dst_info.st_mode) != mode:
                                os.chmod(dst_file, mode)
                            continue
                except OSError:
                    pass
        _write_file_atomic(dst_file, src_bytes, mode=mode, deadline=deadline)

    for root_str, dirnames, filenames in os.walk(dst, topdown=False, followlinks=False):
        preparation._remaining(deadline)
        current = Path(root_str)
        for filename in filenames:
            path = current / filename
            rel = path.relative_to(dst).as_posix()
            if rel not in expected_files:
                _unlink_file_with_retry(path, deadline=deadline)
        for dirname in dirnames:
            path = current / dirname
            rel = path.relative_to(dst).as_posix()
            if rel not in src_dirs:
                try:
                    path.rmdir()
                except OSError:
                    pass


@dataclass
class PersistentMarketplaceTransaction:
    """Retains the prior persistent marketplace and receipt until selector commit."""

    live_market: Path
    live_receipt: Path
    had_prior_market: bool
    had_prior_receipt: bool
    backup_market: Path | None
    backup_receipt: Path | None
    used_exchange: bool
    deadline: float
    receipt_replaced: bool = False
    committed: bool = False
    rolled_back: bool = False

    def commit(self) -> None:
        """Discard rollback backups after the root selector has committed."""
        if self.committed or self.rolled_back:
            return
        self.committed = True
        if self.backup_receipt is not None and os.path.lexists(self.backup_receipt):
            try:
                self.backup_receipt.unlink(missing_ok=True)
            except OSError:
                pass
        if self.backup_market is not None and os.path.lexists(self.backup_market):
            shutil.rmtree(self.backup_market, ignore_errors=True)

    def rollback(self) -> None:
        """Restore the prior marketplace and receipt; retain backups if restoration fails."""
        if self.committed or self.rolled_back:
            return
        # Always grant rollback its own bounded cleanup budget even if publication timed out.
        cleanup_deadline = max(self.deadline, time.monotonic() + _ROLLBACK_MIN_BUDGET_SECONDS)
        market_error: Exception | None = None
        receipt_error: Exception | None = None

        try:
            if not self.had_prior_market:
                if os.path.lexists(self.live_market):
                    shutil.rmtree(self.live_market)
            else:
                if self.backup_market is None or not os.path.lexists(self.backup_market):
                    raise OSError(f"Missing persistent marketplace directory backup: {self.backup_market}")
                if os.path.lexists(self.live_market):
                    if not (self.used_exchange and _exchange_directories(self.backup_market, self.live_market)):
                        _sync_directory_in_place(
                            self.backup_market, self.live_market, deadline=cleanup_deadline,
                        )
                else:
                    _fs.rename_directory(self.backup_market, self.live_market, deadline=cleanup_deadline)
        except Exception as exc:  # noqa: BLE001
            market_error = exc

        try:
            if self.had_prior_receipt:
                if self.backup_receipt is None or not os.path.lexists(self.backup_receipt):
                    raise OSError(f"Missing persistent marketplace receipt backup: {self.backup_receipt}")
                backup_bytes = self.backup_receipt.read_bytes()
                live_matches = (
                    os.path.lexists(self.live_receipt)
                    and self.live_receipt.read_bytes() == backup_bytes
                )
                if not live_matches:
                    _write_file_atomic(self.live_receipt, backup_bytes, mode=0o600)
            elif os.path.lexists(self.live_receipt):
                self.live_receipt.unlink()
        except Exception as exc:  # noqa: BLE001
            receipt_error = exc

        if market_error is not None:
            raise market_error
        if receipt_error is not None:
            raise receipt_error

        # Only clean up backups once restoration has fully succeeded.
        self.rolled_back = True
        if self.backup_receipt is not None and os.path.lexists(self.backup_receipt):
            try:
                self.backup_receipt.unlink(missing_ok=True)
            except OSError:
                pass
        if self.backup_market is not None and os.path.lexists(self.backup_market):
            shutil.rmtree(self.backup_market, ignore_errors=True)


def begin_persistent_marketplace_update(
    target: Path,
    generation_root: Path,
    *,
    deadline: float,
) -> PersistentMarketplaceTransaction:
    """Publish ``generation_root/marketplace`` into constant ``target/marketplace`` transactionally.

    Keeps ``target/marketplace`` continuously present throughout publication (atomic
    Linux ``renameat2(RENAME_EXCHANGE)`` or in-place per-file atomic sync fallback,
    zero symlinks) and returns a transaction handle that retains backups until
    ``commit()`` is called after root selector publication or restores them on
    ``rollback()``.
    """
    preparation._remaining(deadline)
    src_market = generation_root / MARKETPLACE_DIR
    src_receipt = generation_root / MARKETPLACE_MANIFEST_NAME
    _fs.ordinary(src_market)
    _fs.ordinary(src_receipt)
    if not src_market.is_dir() or not src_receipt.is_file():
        raise LocalPromotionError(
            f"Generation is missing marketplace artifacts to publish: {generation_root}"
        )

    nonce = uuid.uuid4().hex[:12]
    staged_market: Path | None = target / f".{MARKETPLACE_DIR}-stage-{nonce}"
    prev_market = target / f".{MARKETPLACE_DIR}-prev-{nonce}"
    live_market = target / MARKETPLACE_DIR
    live_receipt = target / MARKETPLACE_MANIFEST_NAME
    temp_receipt: Path | None = target / f".{MARKETPLACE_MANIFEST_NAME}.{nonce}.tmp"
    backup_receipt: Path | None = target / f".{MARKETPLACE_MANIFEST_NAME}.prev-{nonce}.tmp"

    _fs.ordinary(live_market)
    _fs.ordinary(live_receipt)
    txn: PersistentMarketplaceTransaction | None = None
    had_prior_receipt = os.path.lexists(live_receipt)
    had_prior_market = os.path.lexists(live_market)
    live_identity_before: tuple[int, int] | None = None
    if had_prior_market:
        live_stat = live_market.lstat()
        live_identity_before = (live_stat.st_dev, live_stat.st_ino)
    try:
        assert staged_market is not None and temp_receipt is not None and backup_receipt is not None
        shutil.copytree(src_market, staged_market, symlinks=False)
        _fs.ordinary_tree(staged_market, deadline=deadline)
        _write_temp_bytes(temp_receipt, src_receipt.read_bytes(), mode=0o600)
        if had_prior_receipt:
            _write_temp_bytes(backup_receipt, live_receipt.read_bytes(), mode=0o600)
        else:
            backup_receipt = None

        if not had_prior_market:
            _fs.rename_directory(staged_market, live_market, deadline=deadline)
            staged_market = None
            txn = PersistentMarketplaceTransaction(
                live_market=live_market,
                live_receipt=live_receipt,
                had_prior_market=False,
                had_prior_receipt=had_prior_receipt,
                backup_market=None,
                backup_receipt=backup_receipt,
                used_exchange=False,
                deadline=deadline,
            )
        elif _exchange_directories(staged_market, live_market):
            # staged_market now atomically holds the previous live marketplace.
            exchanged_backup = staged_market
            staged_market = None
            txn = PersistentMarketplaceTransaction(
                live_market=live_market,
                live_receipt=live_receipt,
                had_prior_market=True,
                had_prior_receipt=had_prior_receipt,
                backup_market=exchanged_backup,
                backup_receipt=backup_receipt,
                used_exchange=True,
                deadline=deadline,
            )
        else:
            shutil.copytree(live_market, prev_market, symlinks=False)
            txn = PersistentMarketplaceTransaction(
                live_market=live_market,
                live_receipt=live_receipt,
                had_prior_market=True,
                had_prior_receipt=had_prior_receipt,
                backup_market=prev_market,
                backup_receipt=backup_receipt,
                used_exchange=False,
                deadline=deadline,
            )
            _sync_directory_in_place(staged_market, live_market, deadline=deadline)

        os.replace(temp_receipt, live_receipt)
        temp_receipt = None
        txn.receipt_replaced = True
        return txn
    except BaseException:
        if txn is None:
            if (
                live_identity_before is not None
                and staged_market is not None
                and os.path.lexists(staged_market)
            ):
                staged_stat = staged_market.lstat()
                if (staged_stat.st_dev, staged_stat.st_ino) == live_identity_before:
                    # Exchange completed before interruption; staged_market holds the old live tree.
                    exchanged_backup = staged_market
                    staged_market = None
                    txn = PersistentMarketplaceTransaction(
                        live_market=live_market,
                        live_receipt=live_receipt,
                        had_prior_market=True,
                        had_prior_receipt=had_prior_receipt,
                        backup_market=exchanged_backup,
                        backup_receipt=backup_receipt,
                        used_exchange=True,
                        deadline=deadline,
                    )
            elif not had_prior_market and os.path.lexists(live_market):
                txn = PersistentMarketplaceTransaction(
                    live_market=live_market,
                    live_receipt=live_receipt,
                    had_prior_market=False,
                    had_prior_receipt=had_prior_receipt,
                    backup_market=None,
                    backup_receipt=backup_receipt,
                    used_exchange=False,
                    deadline=deadline,
                )
        if txn is not None:
            try:
                txn.rollback()
            except Exception:  # noqa: BLE001
                pass
        elif backup_receipt is not None and os.path.lexists(backup_receipt):
            try:
                backup_receipt.unlink(missing_ok=True)
            except OSError:
                pass
        raise
    finally:
        if temp_receipt is not None and os.path.lexists(temp_receipt):
            try:
                temp_receipt.unlink(missing_ok=True)
            except OSError:
                pass
        if staged_market is not None and os.path.lexists(staged_market):
            shutil.rmtree(staged_market, ignore_errors=True)


def publish_persistent_marketplace(
    target: Path,
    generation_root: Path,
    *,
    deadline: float,
) -> Path:
    """Publish and immediately commit ``target/marketplace`` from ``generation_root``."""
    txn = begin_persistent_marketplace_update(target, generation_root, deadline=deadline)
    txn.commit()
    return txn.live_market


def remove_persistent_marketplace(target: Path) -> None:
    """Remove any stale constant ``target/marketplace`` when a commit ships no marketplace."""
    for candidate in (target / MARKETPLACE_DIR, target / MARKETPLACE_MANIFEST_NAME):
        if os.path.lexists(candidate):
            _fs.ordinary(candidate)
            if candidate.is_dir():
                shutil.rmtree(candidate, ignore_errors=True)
            else:
                candidate.unlink(missing_ok=True)
