"""Read-only source identity, assembly inventory and installed-content qualification."""
from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import errno
from functools import lru_cache
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time

SOURCE_FILE = "runtime-source.json"
SOURCE_SCHEMA = "copilot-extensions.runtime-source"
_OBJECT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_PACKAGE_VERSION = re.compile(
    r"\d+\.\d+\.\d+(?:[.-]dev\d+)?(?:\+[A-Za-z0-9][A-Za-z0-9._-]*)?"
)
_GENERATED = {
    ".git", ".venv", "__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache",
}


class SourceIdentityError(ValueError):
    """A source deployment does not describe the supplied payload."""



@dataclass(frozen=True)
class SourceIdentity:
    plugin: str
    package_version: str
    source_commit: str
    source_tree: str
    assembly_hash: str
    runtime_version: str

    def document(self) -> dict[str, object]:
        return {"schema": SOURCE_SCHEMA, "version": 1, **asdict(self)}



def runtime_version(package_version: str, commit: str, assembly_hash: str) -> str:
    if not _PACKAGE_VERSION.fullmatch(package_version):
        raise SourceIdentityError("Source deployment requires a supported package version")
    if not _OBJECT_ID.fullmatch(commit) or not _DIGEST.fullmatch(assembly_hash):
        raise SourceIdentityError("Source deployment requires full source and assembly identities")
    separator = "." if "+" in package_version else "+"
    return f"{package_version}{separator}source.{commit}.{assembly_hash[:16]}"



def parse_source_identity(
    data: object, *, package_version: str | None = None, plugin: str | None = None,
) -> SourceIdentity:
    """Parse claimed Source fields, not proof of payload or installed admission."""
    fields = {
        "schema", "version", "plugin", "package_version", "source_commit",
        "source_tree", "assembly_hash", "runtime_version",
    }
    if not isinstance(data, dict) or set(data) != fields:
        raise SourceIdentityError("Source identity has an unsupported field set")
    if data["schema"] != SOURCE_SCHEMA or type(data["version"]) is not int or data["version"] != 1:
        raise SourceIdentityError("Source identity has an unsupported schema or version")
    names = fields - {"schema", "version"}
    if any(not isinstance(data[name], str) or not data[name] for name in names):
        raise SourceIdentityError("Source identity fields must be nonempty strings")
    if (
        (package_version is not None and data["package_version"] != package_version)
        or (plugin is not None and data["plugin"] != plugin)
    ):
        raise SourceIdentityError("Source identity does not match the plugin and package version")
    if not _OBJECT_ID.fullmatch(data["source_tree"]):
        raise SourceIdentityError("Source identity requires a full Git tree identity")
    expected = runtime_version(data["package_version"], data["source_commit"], data["assembly_hash"])
    if data["runtime_version"] != expected:
        raise SourceIdentityError("Source runtime version does not match its immutable inputs")
    return SourceIdentity(
        plugin=data["plugin"],
        package_version=data["package_version"],
        source_commit=data["source_commit"],
        source_tree=data["source_tree"],
        assembly_hash=data["assembly_hash"],
        runtime_version=data["runtime_version"],
    )



def assembly_files(
    payload: Path, *, native_root: Path,
    on_progress: Callable[[], None] | None = None,
) -> list[Path]:
    reparse = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    link_err = "Materialized runtime inputs must not be linked"
    empty_err = "Materialized runtime payload is empty"

    def linked(info: os.stat_result) -> bool:
        return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & reparse)
    root_info = payload.lstat()
    if linked(root_info):
        raise SourceIdentityError(link_err)
    if not stat.S_ISDIR(root_info.st_mode):
        raise SourceIdentityError(empty_err)
    files: list[Path] = []
    stack: list[tuple[Path, bool]] = [(native_root, True)]
    while stack:
        directory, is_root = stack.pop()
        if not is_root:
            di = directory.lstat()
            if linked(di):
                raise SourceIdentityError(link_err)
            if not stat.S_ISDIR(di.st_mode):
                raise SourceIdentityError("Materialized runtime inputs must be ordinary directories")
        with os.scandir(directory) as scanned:
            stats: list[tuple[os.DirEntry[str], os.stat_result]] = []
            for e in scanned:
                n = e.name
                if (is_root and os.path.normcase(n) == SOURCE_FILE) or n.endswith((".pyc", ".pyo")):
                    try:
                        if not e.is_dir(follow_symlinks=True):
                            continue
                    except FileNotFoundError:
                        continue
                stats.append((e, e.stat(follow_symlinks=False)))
        pr = any(os.path.normcase(e.name) == "pyproject.toml" and not linked(i) and stat.S_ISREG(i.st_mode) for e, i in stats)
        subdirs: list[tuple[Path, bool]] = []
        for entry, info in stats:
            n = entry.name
            skip = n in _GENERATED or n.endswith(".egg-info") or (pr and n in ("build", "dist"))
            if linked(info):
                try:
                    ldir = entry.is_dir(follow_symlinks=True)
                except OSError:
                    ldir = False
                if ldir and skip:
                    continue
                raise SourceIdentityError(link_err)
            if stat.S_ISDIR(info.st_mode):
                if not skip:
                    subdirs.append((Path(entry.path), False))
            elif not (is_root and os.path.normcase(n) == "snapshot-provenance.json"):
                files.append(Path(entry.path))
                if on_progress is not None:
                    on_progress()
        stack.extend(reversed(subdirs))
    if not files:
        raise SourceIdentityError(empty_err)
    return files


def assembly_hash(
    payload: Path, *, native_path: Callable[[Path], Path], fingerprint: Callable[..., str],
    on_progress: Callable[[], None] | None = None,
) -> str:
    files = assembly_files(payload, native_root=native_path(payload), on_progress=on_progress)
    return fingerprint(
        files, **({"on_progress": on_progress} if on_progress is not None else {}),
    )


def require_immutable_environment(
    slot: Path, *, error_type: type[RuntimeError], read_json: Callable[[Path], object],
    native_path: Callable[[Path], Path],
) -> None:
    """Keep installed package paths self-contained while permitting atomic cache writes."""
    base = native_path(slot).resolve()

    def text_lines(path: Path) -> list[str]:
        try:
            return native_path(path).read_text(encoding="utf-8-sig").splitlines()
        except UnicodeError as exc:
            raise error_type(f"Invalid installed text metadata: {path}") from exc

    def ordinary(path: Path) -> None:
        try:
            info = native_path(path).lstat()
        except FileNotFoundError:
            # CPython atomically renames its bytecode temporary after enumeration.
            if path.parent.name == "__pycache__" and re.fullmatch(r".+\.pyc\.[0-9]+", path.name):
                return
            raise
        if (
            not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
            or getattr(info, "st_file_attributes", 0) & 0x400
        ):
            raise error_type(f"Installed runtime content must be ordinary files, not redirected: {path}")

    environments = [slot]
    nested = slot / ".venv"
    if os.path.lexists(native_path(nested)):
        ordinary(nested)
        environments.append(nested)
    sites = []
    for environment in environments:
        config = environment / "pyvenv.cfg"
        if os.path.lexists(native_path(config)):
            ordinary(config)
            for line in text_lines(config):
                key, separator, value = line.partition("=")
                if separator and key.strip().casefold() == "include-system-site-packages":
                    if value.strip().casefold() != "false":
                        raise error_type("Deployed Python must not include system site-packages")

        sites.append(environment / "Lib" / "site-packages")
        for name in ("lib", "lib64"):
            library = environment / name
            if os.path.lexists(native_path(library)):
                if not native_path(library).resolve().is_relative_to(base):
                    raise error_type(f"Installed library path escapes its runtime: {library}")
                sites.extend(native_path(library).glob("python*/site-packages"))
    seen = set()
    for site in sites:
        if not os.path.lexists(native_path(site)):
            continue
        resolved = native_path(site).resolve()
        if not resolved.is_relative_to(base):
            raise error_type(f"Installed site-packages escapes its runtime: {site}")
        ordinary(site)
        if resolved in seen:
            continue
        seen.add(resolved)

        def walk_error(error: OSError) -> None:
            raise error

        for directory, directories, files in os.walk(native_path(site), onerror=walk_error):
            parent = site / Path(directory).relative_to(native_path(site))
            for name in directories + files:
                path = parent / name
                ordinary(path)
                if name.casefold().endswith(".egg-link") or name.casefold().startswith("__editable__"):
                    raise error_type(f"Editable installation is not deployable: {path}")
            for name in files:
                path = parent / name
                if name.casefold() == "direct_url.json" and parent.name.casefold().endswith(".dist-info"):
                    try:
                        origin = read_json(native_path(path))
                    except ValueError as exc:
                        raise error_type(f"Invalid installed origin metadata: {path}") from exc
                    if not isinstance(origin, dict) or not isinstance(origin.get("dir_info", {}), dict):
                        raise error_type(f"Invalid installed origin metadata: {path}")
                    editable = origin.get("dir_info", {}).get("editable", False)
                    if editable is not False:
                        raise error_type(f"Editable installation is not deployable: {path}")
                if parent != site or not name.casefold().endswith(".pth"):
                    continue
                for line in text_lines(path):
                    line = line.rstrip()
                    if not line or line.startswith("#"):
                        continue
                    if line.startswith(("import ", "import\t")):
                        if name == "immutable_runtime.pth" and line == (
                            "import sys; sys.dont_write_bytecode = True"
                        ):
                            continue
                        if name == "_virtualenv.pth" and line == "import _virtualenv":
                            if native_path(site / "_virtualenv.py").is_file():
                                continue
                        if name == "distutils-precedence.pth" and line == (
                            "import os; var = 'SETUPTOOLS_USE_DISTUTILS'; "
                            "enabled = os.environ.get(var, 'local') == 'local'; "
                            "enabled and __import__('_distutils_hack').add_shim();"
                        ) and native_path(site / "_distutils_hack" / "__init__.py").is_file():
                            continue
                        if (
                            name == "pywin32.pth" and line == "import pywin32_bootstrap"
                            and native_path(site / "win32" / "lib" / "pywin32_bootstrap.py").is_file()
                            and native_path(site / "pywin32_system32").is_dir()
                        ):
                            continue
                        raise error_type(f"Unverified executable installed path hook: {path}")
                    if not native_path(site / line).resolve().is_relative_to(base):
                        raise error_type(f"Installed path hook escapes its runtime: {path}")


def _windows_native_path(path: Path) -> str:
    value = os.path.abspath(path)
    if sys.platform == "win32" and not value.startswith("\\\\?\\"):
        return "\\\\?\\UNC\\" + value[2:] if value.startswith("\\\\") else "\\\\?\\" + value
    return value


@lru_cache(maxsize=1)
def windows_token_user_sid() -> str:
    """Return the current process TokenUser SID string on Windows."""
    if sys.platform != "win32":
        return ""
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    advapi.OpenProcessToken.argtypes = [w.HANDLE, w.DWORD, ctypes.POINTER(w.HANDLE)]
    advapi.OpenProcessToken.restype = w.BOOL
    advapi.GetTokenInformation.argtypes = [
        w.HANDLE, ctypes.c_int, w.LPVOID, w.DWORD, ctypes.POINTER(w.DWORD),
    ]
    advapi.GetTokenInformation.restype = w.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [w.LPVOID, ctypes.POINTER(w.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = w.BOOL
    token, text, needed = w.HANDLE(), w.LPWSTR(), w.DWORD()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user_ptr = ctypes.cast(buf, ctypes.POINTER(w.LPVOID)).contents.value
        if not advapi.ConvertSidToStringSidW(user_ptr, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(text, w.LPVOID))
    finally:
        kernel.CloseHandle(token)


def _windows_private_sddl(sid: str) -> str:
    return f"O:{sid}D:P(A;OICI;FA;;;{sid})(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)"


def mkdir_private(path: Path, *, parents: bool = False, exist_ok: bool = False) -> Path:
    """Create a private directory pinning explicit TokenUser ownership/DACL on Windows."""
    if sys.platform != "win32":
        path.mkdir(mode=0o700, parents=parents, exist_ok=exist_ok)
        return path
    import ctypes
    from ctypes import wintypes as w

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [("length", w.DWORD), ("descriptor", w.LPVOID), ("inherit", w.BOOL)]

    if parents:
        path.parent.mkdir(parents=True, exist_ok=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    kernel.CreateDirectoryW.argtypes = [w.LPCWSTR, ctypes.POINTER(_SecurityAttributes)]
    kernel.CreateDirectoryW.restype = w.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), w.LPVOID,
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    descriptor = w.LPVOID()
    sddl = _windows_private_sddl(windows_token_user_sid())
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    native = _windows_native_path(path)
    try:
        attrs = _SecurityAttributes(ctypes.sizeof(_SecurityAttributes), descriptor, False)
        created = kernel.CreateDirectoryW(native, ctypes.byref(attrs))
        error = 0 if created else ctypes.get_last_error()
    finally:
        kernel.LocalFree(descriptor)
    if not created:
        if error in (80, 183):
            if exist_ok:
                info = os.lstat(native)
                if (
                    stat.S_ISDIR(info.st_mode)
                    and not (getattr(info, "st_file_attributes", 0) & 0x400)
                ):
                    return path
            raise FileExistsError(errno.EEXIST, "Private directory already exists", str(path))
        if error in (2, 3):
            raise FileNotFoundError(errno.ENOENT, "Private directory parent is missing", str(path))
        if error == 5:
            raise PermissionError(errno.EACCES, "Private directory creation denied", str(path))
        raise ctypes.WinError(error)
    return path


@contextmanager
def private_staging_dir(parent: Path, *, prefix: str = ".stage-") -> Iterator[Path]:
    """Create a private staging directory whose Windows ACL pins explicit TokenUser."""
    if sys.platform != "win32":
        with tempfile.TemporaryDirectory(prefix=prefix, dir=parent) as temporary:
            yield Path(temporary)
        return
    staging: Path | None = None
    for _ in range(64):
        candidate = parent / f"{prefix}{secrets.token_hex(8)}"
        try:
            mkdir_private(candidate, exist_ok=False)
            staging = candidate
            break
        except FileExistsError:
            continue
    if staging is None:
        raise FileExistsError(errno.EEXIST, "Could not allocate private staging directory", str(parent))
    try:
        yield staging
    finally:
        native = _windows_native_path(staging)
        for attempt in range(5):
            if not os.path.lexists(native):
                break
            try:
                shutil.rmtree(native)
                break
            except FileNotFoundError:
                break
            except OSError as error:
                if getattr(error, "winerror", None) not in (5, 32, 33) or attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))


def pin_and_verify_private_directory_acl(path: Path) -> None:
    """Pin explicit TokenUser ownership/DACL on a Windows directory tree and verify it."""
    if sys.platform != "win32":
        return
    import ctypes
    from ctypes import wintypes as w

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.LocalFree.argtypes = [w.LPVOID]
    kernel.LocalFree.restype = w.LPVOID
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        w.LPCWSTR, w.DWORD, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.DWORD),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = w.BOOL
    advapi.GetSecurityDescriptorOwner.argtypes = [
        w.LPVOID, ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.BOOL),
    ]
    advapi.GetSecurityDescriptorOwner.restype = w.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        w.LPVOID, ctypes.POINTER(w.BOOL), ctypes.POINTER(w.LPVOID), ctypes.POINTER(w.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = w.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID,
    ]
    advapi.SetNamedSecurityInfoW.restype = w.DWORD
    advapi.GetNamedSecurityInfoW.argtypes = [
        w.LPWSTR, ctypes.c_int, w.DWORD, w.LPVOID, w.LPVOID, w.LPVOID, w.LPVOID,
        ctypes.POINTER(w.LPVOID),
    ]
    advapi.GetNamedSecurityInfoW.restype = w.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        w.LPVOID, w.DWORD, w.DWORD, ctypes.POINTER(w.LPWSTR), ctypes.POINTER(w.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = w.BOOL

    sid = windows_token_user_sid()
    native = _windows_native_path(path)
    descriptor = w.LPVOID()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        _windows_private_sddl(sid), 1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    canonical_sid = sid

    def _read_sddl(target: str) -> str:
        observed_sd, observed_text = w.LPVOID(), w.LPWSTR()
        read_err = advapi.GetNamedSecurityInfoW(
            target, 1, 0x5, None, None, None, None, ctypes.byref(observed_sd),
        )
        if read_err:
            raise ctypes.WinError(read_err)
        try:
            if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                observed_sd, 1, 0x5, ctypes.byref(observed_text), None,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                return observed_text.value or ""
            finally:
                kernel.LocalFree(ctypes.cast(observed_text, w.LPVOID))
        finally:
            kernel.LocalFree(observed_sd)

    try:
        expected_owner_text = w.LPWSTR()
        if advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            descriptor, 1, 0x1, ctypes.byref(expected_owner_text), None,
        ):
            try:
                owner_sddl = expected_owner_text.value or ""
                if owner_sddl.startswith("O:"):
                    canonical_sid = owner_sddl[2:]
            finally:
                kernel.LocalFree(ctypes.cast(expected_owner_text, w.LPVOID))
        owner_sid, dacl = w.LPVOID(), w.LPVOID()
        owner_defaulted, dacl_present, dacl_defaulted = w.BOOL(), w.BOOL(), w.BOOL()
        if not advapi.GetSecurityDescriptorOwner(
            descriptor, ctypes.byref(owner_sid), ctypes.byref(owner_defaulted),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi.GetSecurityDescriptorDacl(
            descriptor, ctypes.byref(dacl_present), ctypes.byref(dacl), ctypes.byref(dacl_defaulted),
        ) or not dacl_present.value:
            raise ctypes.WinError(ctypes.get_last_error())

        def _pin_and_verify(target: str) -> None:
            err = advapi.SetNamedSecurityInfoW(target, 1, 0x80000005, owner_sid, None, dacl, None)
            if err == 5:
                err = advapi.SetNamedSecurityInfoW(target, 1, 0x80000004, None, None, dacl, None)
                if err:
                    raise ctypes.WinError(err)
                err = advapi.SetNamedSecurityInfoW(target, 1, 0x00000001, owner_sid, None, None, None)
            if err:
                raise ctypes.WinError(err)
            sddl = _read_sddl(target)
            if (
                not sddl.startswith(f"O:{canonical_sid}D:P")
                or f"(A;OICI;FA;;;{canonical_sid})" not in sddl
                or ";;;OW)" in sddl
            ):
                raise PermissionError(f"Private directory ACL verification failed for {target}: {sddl}")

        _pin_and_verify(native)
        # Walk non-linked descendant directories so any protected child DACL
        # (e.g. mkdir(mode=0o700)) that blocked parent propagation is repaired too.
        for current_root, dirnames, _filenames in os.walk(native, followlinks=False):
            ordinary_dirs: list[str] = []
            for dirname in dirnames:
                child = os.path.join(current_root, dirname)
                info = os.lstat(child)
                if (
                    stat.S_ISLNK(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & 0x400
                ):
                    continue
                ordinary_dirs.append(dirname)
                child_sddl = _read_sddl(child)
                if (
                    "D:P" in child_sddl
                    or ";;;OW)" in child_sddl
                    or f";;;{canonical_sid})" not in child_sddl
                ):
                    _pin_and_verify(child)
            dirnames[:] = ordinary_dirs
    finally:
        kernel.LocalFree(descriptor)
