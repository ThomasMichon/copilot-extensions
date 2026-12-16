"""Isolated installed-content and health verification for runtime construction."""
from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import subprocess
from typing import TYPE_CHECKING

from installer_dependency_policy import DependencyPolicyError, _native_retained_path
from installer_wheel_inputs import WheelDeadlineError, WheelError, _ordinary
from installer_wheel_snapshot import WheelInstallInputs, WheelReuseInputs, _digest, _open, _unchanged

if TYPE_CHECKING:
    from installer_source_build import SourceWheelInputs


_ORDERED_WHEEL_MEMBER_CHECK = """
def _verify_wheel_members(rows, check):
    from collections import deque
    from concurrent.futures import Future, ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=4) as executor:
        pending = deque()
        iterator = iter(rows)
        def append():
            try:
                row = next(iterator)
            except StopIteration:
                return False
            except BaseException as error:
                failed = Future()
                failed.set_exception(error)
                pending.append(failed)
                return False
            try:
                pending.append(executor.submit(check, row))
            except BaseException as error:
                failed = Future()
                failed.set_exception(error)
                pending.append(failed)
                return False
            return True
        more = True
        for _ in range(4):
            more = append()
            if not more:
                break
        while pending:
            pending.popleft().result()
            if more:
                more = append()
"""


_SOURCE_WHEEL_CONTENT_CHECK = """
for name, wheel in (source_wheels or {}).items():
    distribution = importlib.metadata.distribution(name)
    files = wheel["files"]
    assert isinstance(files, dict) and files, f"{name} has no inspected source wheel contents"
    for member, digest in files.items():
        relative = pathlib.PurePosixPath(member)
        assert not relative.is_absolute() and ".." not in relative.parts and \
            chr(92) not in member, "unsafe source wheel member"
        installed_file = pathlib.Path(distribution.locate_file(member)).resolve()
        assert resolved(installed_file).is_relative_to(slot) and installed_file.stat().st_size <= 64 << 20 and \
            hashlib.sha256(installed_file.read_bytes()).hexdigest() == digest, \
            f"{name} installed content differs from its source wheel: {member}"
"""

_PREPARE_INSTALLED_CHECK = """
import hashlib, importlib, importlib.metadata, json, pathlib, sys
slot = pathlib.Path(sys.argv[1]).resolve()
native_slot = pathlib.Path(sys.argv[6]).resolve()
def resolved(path):
    physical = pathlib.Path(path).resolve()
    if physical.is_relative_to(native_slot):
        return slot / physical.relative_to(native_slot)
    return physical
source_wheels = json.loads((pathlib.Path(sys.argv[6]) / ".runtime-input-origins.json").read_text()).get("source_wheels")
if sys.argv[5]:
    assert hashlib.sha256(json.dumps(source_wheels, sort_keys=True, separators=(",", ":")).encode()).hexdigest() \
        == sys.argv[5], "source wheel evidence differs before preparation"
""" + _SOURCE_WHEEL_CONTENT_CHECK + """
module = importlib.import_module(sys.argv[2])
assert module.__file__ and resolved(module.__file__).is_relative_to(slot), \
    "construction module is outside the candidate runtime"
getattr(module, sys.argv[3])(json.loads(sys.argv[4]))
"""

class HealthRepairRequired(RuntimeError):
    """Published health needs a distinct generation, never an in-place rebuild."""


def application_uv_selection(application: Path) -> bool:
    """Inspect explicit executable support in the selected POSIX application."""
    entry = application / "install.sh"
    _ordinary(entry)
    prefix = b"#!/bin/sh\n# installer-uv-selection: absolute/v1\n"
    with _open(entry) as stream:
        return stream.read(len(prefix)) == prefix


def _strip_windows_extended_prefix(raw: str) -> str:
    cleaned = raw.strip()
    lower = cleaned.lower()
    if lower.startswith("\\\\?\\unc\\") or lower.startswith("//?/unc/"):
        return "\\\\" + cleaned[8:]
    if lower.startswith("\\\\?\\") or lower.startswith("//?/"):
        return cleaned[4:]
    return cleaned


def _windows_volume_root(raw: str, *, cwd: str) -> str:
    cleaned = _strip_windows_extended_prefix(raw)
    if not cleaned:
        return ""
    if cleaned.startswith(("\\\\", "//")):
        parts = [part for part in cleaned[2:].replace("/", "\\").split("\\") if part]
        return f"\\\\{parts[0].lower()}\\{parts[1].lower()}" if len(parts) >= 2 else ""
    if len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha():
        return f"{cleaned[0].lower()}:"
    return _windows_volume_root(cwd, cwd="") if cwd else ""


def _slot_fallback_uv_cache(
    target: Path | PureWindowsPath | str, *, windows: bool = True,
) -> str | None:
    if windows:
        resolved = PureWindowsPath(_strip_windows_extended_prefix(str(target)))
        for ancestor in (resolved, *resolved.parents):
            if ancestor.name == "versions" and ancestor.parent != ancestor:
                return str(ancestor.parent / "cache" / "uv")
        return None
    posix_target = PurePosixPath(str(target))
    for posix_ancestor in (posix_target, *posix_target.parents):
        if posix_ancestor.name == "versions" and posix_ancestor.parent != posix_ancestor:
            return str(posix_ancestor.parent / "cache" / "uv")
    return None


def _nearest_existing_stat_dev(path: PurePosixPath | Path) -> int | None:
    if os.name == "nt":
        return None
    candidate_path = Path(str(path))
    for candidate in (candidate_path, *candidate_path.parents):
        try:
            return os.stat(candidate).st_dev
        except OSError:
            continue
    return None


def _target_existing_stat_dev(path: PurePosixPath | Path) -> int | None:
    """Measure the destination directory's filesystem, never a symlinked venv interpreter."""
    if os.name == "nt":
        return None
    import stat as _stat

    candidate_path = Path(str(path))
    for candidate in (candidate_path, *candidate_path.parents):
        try:
            info = candidate.lstat()
        except OSError:
            continue
        if _stat.S_ISDIR(info.st_mode):
            return info.st_dev
        if candidate.parent != candidate:
            continue
        return info.st_dev
    return None


def _posix_default_uv_cache(env: dict[str, str]) -> PurePosixPath | None:
    xdg = env.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return PurePosixPath(xdg) / "uv"
    home = env.get("HOME", "").strip()
    if home:
        return PurePosixPath(home) / ".cache" / "uv"
    return None


def _resolve_windows_reparse_target(raw: str, *, cwd: str) -> str:
    """Resolve an existing Windows junction/symlink ancestor when running on Windows."""
    cleaned = _strip_windows_extended_prefix(raw)
    if os.name != "nt" or not cleaned:
        return cleaned
    candidate = Path(cleaned)
    if not candidate.is_absolute():
        candidate = Path(_strip_windows_extended_prefix(cwd)) / candidate
    for probe in (candidate, *candidate.parents):
        try:
            if probe.exists():
                resolved = str(probe.resolve())
                return _strip_windows_extended_prefix(resolved)
        except OSError:
            continue
    return cleaned


def clamp_same_volume_uv_cache(
    env: dict[str, str],
    target: Path | PureWindowsPath | str,
    *,
    fallback_cache: Path | PureWindowsPath | str | None = None,
    is_windows: bool | None = None,
    cwd: str | None = None,
) -> dict[str, str]:
    """Keep UV_CACHE_DIR on target's volume/filesystem so uv hardlinks succeed."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    base_cwd = os.getcwd() if cwd is None else cwd
    if not windows:
        chosen = (
            str(fallback_cache) if fallback_cache is not None
            else _slot_fallback_uv_cache(target, windows=False)
        )
        target_path = PurePosixPath(str(target))
        if not target_path.is_absolute():
            target_path = PurePosixPath(base_cwd) / target_path
        if "UV_CACHE_DIR" not in env:
            default_cache = _posix_default_uv_cache(env)
            if default_cache is None or chosen is None:
                return env
            if not default_cache.is_absolute():
                default_cache = PurePosixPath(base_cwd) / default_cache
            target_dev = _target_existing_stat_dev(target_path)
            default_dev = _nearest_existing_stat_dev(default_cache)
            if target_dev is None or default_dev is None or default_dev == target_dev:
                return env
            chosen_path = PurePosixPath(chosen)
            if not chosen_path.is_absolute():
                chosen_path = PurePosixPath(base_cwd) / chosen_path
            chosen_dev = _target_existing_stat_dev(chosen_path)
            if chosen_dev is None or chosen_dev == target_dev:
                updated = dict(env)
                updated["UV_CACHE_DIR"] = chosen
                return updated
            return env
        raw_cache = env.get("UV_CACHE_DIR", "")
        if not raw_cache.strip():
            updated = dict(env)
            if chosen is not None:
                updated["UV_CACHE_DIR"] = chosen
            else:
                updated.pop("UV_CACHE_DIR", None)
            return updated
        cache_path = PurePosixPath(raw_cache)
        if not cache_path.is_absolute():
            cache_path = PurePosixPath(base_cwd) / cache_path
        target_dev = _target_existing_stat_dev(target_path)
        cache_dev = _nearest_existing_stat_dev(cache_path)
        if target_dev is None or cache_dev is None or cache_dev == target_dev:
            return env
        updated = dict(env)
        if chosen is not None:
            chosen_path = PurePosixPath(chosen)
            if not chosen_path.is_absolute():
                chosen_path = PurePosixPath(base_cwd) / chosen_path
            chosen_dev = _target_existing_stat_dev(chosen_path)
            if chosen_dev is None or chosen_dev == target_dev:
                updated["UV_CACHE_DIR"] = chosen
            else:
                updated.pop("UV_CACHE_DIR", None)
        else:
            updated.pop("UV_CACHE_DIR", None)
        return updated
    cache_keys = [key for key in env if key.upper() == "UV_CACHE_DIR"]
    target_root = _windows_volume_root(str(target), cwd=base_cwd)
    if not target_root:
        return env
    chosen = (
        str(fallback_cache) if fallback_cache is not None
        else _slot_fallback_uv_cache(target, windows=True)
    )
    if not cache_keys:
        local_app_data = next((value for key, value in env.items() if key.upper() == "LOCALAPPDATA"), "")
        if not local_app_data.strip():
            return env
        default_root = _windows_volume_root(local_app_data, cwd=base_cwd)
        if not default_root or default_root == target_root:
            return env
        if chosen is not None and _windows_volume_root(chosen, cwd=base_cwd) == target_root:
            updated = dict(env)
            updated["UV_CACHE_DIR"] = chosen
            return updated
        return env
    raw_cache = env.get("UV_CACHE_DIR", env[cache_keys[-1]])
    resolved_cache = (
        _resolve_windows_reparse_target(raw_cache, cwd=base_cwd) if raw_cache.strip() else ""
    )
    cache_root = _windows_volume_root(resolved_cache, cwd=base_cwd) if resolved_cache else ""
    if cache_root and cache_root == target_root:
        return env
    updated = {key: value for key, value in env.items() if key.upper() != "UV_CACHE_DIR"}
    if chosen is not None and _windows_volume_root(chosen, cwd=base_cwd) == target_root:
        updated["UV_CACHE_DIR"] = chosen
    return updated


def resolve_uv_working_directory(base: Path | PureWindowsPath | str, env: dict[str, str]) -> str:
    """Resolve UV_WORKING_DIR against base (matching installer_dependency_arguments)."""
    raw_base = _strip_windows_extended_prefix(str(base))
    directory = env.get("UV_WORKING_DIR")
    if not directory:
        return raw_base
    if os.name == "nt" or _windows_volume_root(raw_base, cwd=""):
        return str(PureWindowsPath(raw_base) / _strip_windows_extended_prefix(directory))
    return str((Path(raw_base).resolve() / directory).resolve())


def application_staging_environment(
    application: Path,
    uv: Path,
    base_python: Path,
    *,
    slot: Path | None = None,
    cwd: Path | str | None = None,
) -> dict[str, str]:
    """Keep marked UV selection separate from ordinary legacy PATH lookup."""
    exact_uv = os.name != "nt" and application_uv_selection(application)
    env = {
        **{
            key: value for key, value in os.environ.items()
            if key.upper() not in ("UV_NO_CACHE", "UV_LINK_MODE")
        },
        **(
            {"COPILOT_INSTALLER_UV": str(uv)} if exact_uv else
            {"PATH": str(uv.parent) + os.pathsep + os.environ.get("PATH", "")}
        ),
        "UV_PYTHON": str(base_python), "UV_PYTHON_DOWNLOADS": "never", "UV_OFFLINE": "1",
        "UV_NO_CACHE": "0",
    }
    return clamp_same_volume_uv_cache(
        env, slot if slot is not None else application,
        cwd=str(cwd) if cwd is not None else None,
    )


def verify_installed_inputs(
    slot: Path, python: Path | None, module: str, *,
    origins: dict[str, str], extras: tuple[str, ...],
    local_packages: tuple[str, ...] | None, excluded_packages: list[str],
    wheel_inputs: WheelInstallInputs | WheelReuseInputs | None,
    source_wheels: SourceWheelInputs | None = None,
    health_callable: str | None = None, require_frozen_origin: bool = True,
    confirm_source_contents: bool = False, run: Callable[[list[str]], object],
) -> None:
    """Verify installed construction facts without inventing a source project."""
    if python is None:
        raise HealthRepairRequired(
            f"Runtime {slot.name} has no installed interpreter; "
            "use distinct-generation health repair, not an in-place rebuild."
        )
    nested = python.parent.parent.name == ".venv" and (slot / "application.json").is_file()
    if nested and wheel_inputs is not None:
        verify_application_wheels(wheel_inputs, slot)
    wheel_receipt = wheel_inputs.receipt() if wheel_inputs is not None else None
    origins_argument = json.dumps(origins)
    wheel_argument = ""
    source_argument = (
        hashlib.sha256(source_wheels.canonical).hexdigest()
        if source_wheels is not None else ""
    )
    if wheel_receipt is not None:
        origins_argument = hashlib.sha256(json.dumps(
            origins, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        wheel_argument = hashlib.sha256(json.dumps(
            wheel_receipt, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
    probe = """
import hashlib, importlib, importlib.metadata, importlib.util, json, pathlib, re, sys
from urllib.parse import unquote, urlsplit
slot = pathlib.Path(sys.argv[1]).resolve()
nested = (slot / "application.json").is_file() and (slot / ".venv").is_dir() and pathlib.Path(sys.prefix).samefile(slot / ".venv")
if nested:
    spec = importlib.util.spec_from_file_location(
        "_installed_runtime_paths", slot / "runtime" / "versioned_runtime.py",
    )
    paths = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(paths)
    native_path = paths._runtime_component("installer_dependency_config").native_retained_path
    def resolved(path):
        return pathlib.Path(paths._normalize_windows_extended_path(str(pathlib.Path(path).resolve())))
    slot = resolved(slot)
else:
    resolved = lambda path: pathlib.Path(path).resolve()
if sys.platform == "win32":
    # Metadata checks retain construction's physical long-path spelling.
    native_slot = pathlib.Path(sys.argv[11]).resolve()
    original_resolved = resolved
    def resolved(path):
        physical = pathlib.Path(path).resolve()
        if physical.is_relative_to(native_slot):
            return slot / physical.relative_to(native_slot)
        return original_resolved(physical)
    sys.path[:] = [
        str(native_slot / resolved(entry).relative_to(slot))
        if entry and resolved(entry).is_relative_to(slot) else entry
        for entry in sys.path
    ]
assert sys.version_info >= (3, 11), "installer runtime requires Python 3.11+"
wheel_binding = sys.argv[9]
expected_origins = None if wheel_binding else json.loads(sys.argv[3])
expected_extras = json.loads(sys.argv[6])
expected_selection = json.loads(sys.argv[7])
excluded_packages = json.loads(sys.argv[8])
expected_wheels = None
source_wheels = None
proof = pathlib.Path(sys.argv[11]) / ".runtime-input-origins.json"
assert not proof.is_symlink(), "frozen origin evidence is a symlink"
if sys.argv[5] == "fresh" or expected_extras or expected_selection is not None or wheel_binding:
    assert proof.is_file(), "fresh runtime has no frozen origin evidence"
recorded_origins = None
if proof.exists():
    receipt = json.loads(proof.read_text(encoding="utf-8"))
    assert receipt["schema"] == "installer-engine.frozen-input-origins" and \
        type(receipt["version"]) is int and receipt["version"] == (2 if wheel_binding else 1), \
        "frozen origin evidence has an unsupported schema"
    recorded_origins = receipt["packages"]
    source_wheels = receipt.get("source_wheels")
    if sys.argv[10]:
        assert hashlib.sha256(json.dumps(source_wheels, sort_keys=True, separators=(",", ":")).encode()).hexdigest() \
            == sys.argv[10], "source wheel evidence differs from construction"
    if source_wheels is not None:
        assert not wheel_binding and isinstance(source_wheels, dict) and \
            source_wheels and set(source_wheels) == set(recorded_origins), \
            "source wheel evidence differs from its origins"
        expected_origins = {
            re.sub(r"[-_.]+", "-", name).lower(): origin
            for name, origin in expected_origins.items()
        }
    if wheel_binding:
        expected_wheels = receipt["wheel_inputs"]
        assert hashlib.sha256(json.dumps(expected_wheels, sort_keys=True, separators=(",", ":")).encode()).hexdigest() \
            == wheel_binding, "frozen origin evidence differs from the selected wheel inputs"
        assert isinstance(recorded_origins, dict) and set(recorded_origins) == set(expected_wheels["distributions"]), \
            "frozen origin evidence does not cover the complete wheel closure"
        if sys.argv[5] == "fresh":
            assert hashlib.sha256(json.dumps(recorded_origins, sort_keys=True, separators=(",", ":")).encode()).hexdigest() \
                == sys.argv[3], "frozen origin evidence differs from construction"
        expected_origins = recorded_origins
    else:
        assert receipt.get("wheel_inputs") is None, \
            "source origin evidence unexpectedly contains wheel inputs"
    assert receipt.get("extras", []) == expected_extras, \
        "frozen origin evidence differs from the selected dependency profile"
    assert receipt.get("local_packages") == expected_selection, \
        "frozen origin evidence differs from the selected local packages"
    assert isinstance(recorded_origins, dict) and set(recorded_origins) == set(expected_origins), \
        "frozen origin evidence does not cover the dependency graph"
    if sys.argv[5] == "fresh":
        assert recorded_origins == expected_origins, "frozen origin evidence differs from construction"
if expected_wheels is not None:
    import re
    installed = [
        re.sub(r"[-_.]+", "-", distribution.metadata["Name"]).lower()
        for distribution in importlib.metadata.distributions()
    ]
    assert len(installed) == len(set(installed)) and set(installed) == set(expected_origins), \
        "installed distribution set differs from the complete wheel closure"
for name, expected in expected_origins.items():
    distribution = importlib.metadata.distribution(name)
    assert resolved(distribution.locate_file("")).is_relative_to(slot), \
        f"{name} metadata is outside the candidate runtime"
    origin = json.loads(distribution.read_text("direct_url.json") or "{}")
    if expected_wheels is not None or source_wheels is not None:
        wheel = expected_wheels["distributions"][name] if expected_wheels is not None else source_wheels[name]
        assert distribution.version == wheel["version"], f"{name} installed version differs from inspected metadata"
        archive = origin.get("archive_info")
        digest = wheel["sha256"].removeprefix("sha256:")
        assert "dir_info" not in origin and isinstance(archive, dict) and \
            set(archive) <= {"hash", "hashes"} and \
            archive.get("hash", "sha256=" + digest) == "sha256=" + digest and \
            (archive == {} or archive.get("hashes") == {"sha256": digest}) and \
            (nested or str(origin.get("url", "")).endswith("#sha256=" + digest)), \
            f"{name} was not installed from the inspected wheel archive"
    else:
        assert origin.get("dir_info") == {"editable": False} or \
            origin.get("dir_info") == {}, f"{name} is not a non-editable local installation"
    if nested and expected_wheels is not None:
        actual = urlsplit(origin.get("url", ""))
        copied = urlsplit((slot / "wheels" / wheel["filename"]).as_uri())
        assert actual.scheme == copied.scheme and actual.netloc == copied.netloc and \
            unquote(actual.path) == unquote(copied.path) and not actual.query and not actual.fragment, \
            f"{name} was not installed from its pinned slot wheel"
        if name in (expected_selection or []):
            import base64, csv, io, sysconfig, zipfile
            with zipfile.ZipFile(slot / "wheels" / wheel["filename"]) as bundle:
                records = [
                    member for member in bundle.namelist()
                    if member.count("/") == 1 and member.endswith(".dist-info/RECORD")
                ]
                assert len(records) == 1, f"{name} has ambiguous installed wheel RECORD"
                data_directory = records[0].removesuffix(".dist-info/RECORD") + ".data"
                data = bundle.read(records[0])
                assert len(data) <= 4 << 20, f"{name} wheel RECORD exceeds its bound"
                def check_member(row):
                    member, recorded_hash, recorded_size = row
                    if member == records[0]:
                        return
                    relative = pathlib.PurePosixPath(member)
                    assert not relative.is_absolute() and ".." not in relative.parts and \
                        not pathlib.PureWindowsPath(member).drive and chr(92) not in member, \
                        f"{name} has an unsafe wheel member: {member}"
                    if relative.parts[0] == data_directory:
                        assert len(relative.parts) >= 3 and relative.parts[1] in \
                            {"data", "purelib", "platlib"}, \
                            f"{name} has an unsupported wheel relocation: {member}"
                        # Wheel .data members are spread into the interpreter's install scheme.
                        destination = pathlib.Path(sysconfig.get_path(relative.parts[1]))
                        path = resolved(destination.joinpath(*relative.parts[2:]))
                    else:
                        path = resolved(distribution.locate_file(member))
                    native = pathlib.Path(native_path(path))
                    assert path.is_relative_to(slot) and native.stat().st_size == int(recorded_size), \
                        f"{name} installed member differs from its wheel: {member}"
                    algorithm, encoded = recorded_hash.split("=", 1)
                    digest = hashlib.new(algorithm)
                    with native.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1 << 16), b""):
                            digest.update(chunk)
                    assert base64.urlsafe_b64encode(digest.digest()).rstrip(b"=").decode() == encoded, \
                        f"{name} installed content differs from its wheel: {member}"
                _verify_wheel_members(csv.reader(io.StringIO(data.decode("utf-8"))), check_member)
    elif sys.argv[5] == "fresh":
        assert origin.get("url") == expected, f"{name} was not installed from frozen input"
    elif recorded_origins is not None:
        assert origin.get("url") == recorded_origins[name], \
            f"{name} differs from its recorded frozen installation origin"
    else:
        staging = (slot.parent.parent / ".installer-inputs").as_uri() + "/frozen-"
        assert str(origin.get("url", "")).startswith(staging), \
            f"{name} has no attributable frozen installation origin"
for name in excluded_packages:
    try:
        importlib.metadata.distribution(name)
    except importlib.metadata.PackageNotFoundError:
        continue
    raise AssertionError(f"excluded local package is installed: {name}")
"""
    probe = _ORDERED_WHEEL_MEMBER_CHECK + probe
    if confirm_source_contents:
        probe += _SOURCE_WHEEL_CONTENT_CHECK
    probe = "import sys\ntry:\n" + "".join(
        "    " + line + "\n" for line in probe.splitlines()
    ) + """except Exception:
    if sys.argv[5] == "receipt-reuse":
        print("Published runtime input evidence differs from installed inputs", file=sys.stderr)
        raise SystemExit(74)
    raise
if sys.platform == "win32":
    # Dependency imports may join ".." to __file__, which extended paths reject.
    sys.path[:] = [
        str(resolved(entry)) if entry and resolved(entry).is_relative_to(slot) else entry
        for entry in sys.path
    ]
module = importlib.import_module(sys.argv[2])
assert module.__file__ and resolved(module.__file__).is_relative_to(slot), \
    "health module is outside the candidate runtime"
if sys.argv[4]:
    getattr(module, sys.argv[4])()
"""
    try:
        run(
            [str(python), "-I", "-B", "-c", probe, str(slot), module, origins_argument,
             health_callable or "", "fresh" if require_frozen_origin else (
                 "receipt-reuse" if isinstance(wheel_inputs, WheelReuseInputs) else "reuse"
             ),
             json.dumps(extras), json.dumps(local_packages), json.dumps(excluded_packages),
             wheel_argument, source_argument, _native_retained_path(slot)],
        )
        if nested and wheel_inputs is not None:
            verify_application_wheels(wheel_inputs, slot)
    except subprocess.CalledProcessError as error:
        if isinstance(wheel_inputs, WheelReuseInputs) and getattr(error, "returncode", None) == 74:
            raise DependencyPolicyError("Published runtime input evidence differs from installed inputs") from error
        if require_frozen_origin:
            raise
        raise HealthRepairRequired(
            f"Published runtime {slot.name} failed isolated installed health; "
            f"use distinct-generation repair.\n{getattr(error, 'stderr', None) or error}"
        ) from error

def verify_application_wheels(
    wheel_inputs: WheelInstallInputs | WheelReuseInputs, slot: Path,
) -> None:
    expected = {
        filename: digest for _name, _version, filename, digest in wheel_inputs.distributions
    }
    directory = slot / "wheels"
    try:
        if (
            directory.is_symlink()
            or getattr(directory.lstat(), "st_file_attributes", 0) & 0x400
            or {path.name for path in directory.iterdir()} != set(expected)
        ):
            raise HealthRepairRequired("Application wheel set differs from its retained construction inputs")
        for filename, digest in expected.items():
            path = directory / filename
            before = _ordinary(path)
            with _open(path) as stream:
                opened = _unchanged(path, before, stream)
                if _digest(stream, before.st_size, wheel_inputs.deadline)[0] != digest:
                    raise HealthRepairRequired("Application wheel differs from its retained construction inputs")
                _unchanged(path, before, stream, opened=opened)
    except WheelDeadlineError:
        raise
    except (FileNotFoundError, NotADirectoryError, WheelError) as error:
        raise HealthRepairRequired(
            "Application wheel content is not reusable; select a distinct repair generation"
        ) from error
