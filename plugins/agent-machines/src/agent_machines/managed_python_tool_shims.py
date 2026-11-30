"""Launchers, the content-addressed stdlib launcher directories and the install-root
ownership record of the ``versioned-python-tool`` manager.

The shared entry directory is never overwritten blindly: every launcher is published
with an atomic no-overwrite create, and launcher directories are collected only when
no recorded launcher of this install still references them.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import stat
import tempfile
from pathlib import Path
from typing import cast

from agent_procutil.managed_python import _SELECTION_ENV

from .managed_python_tool_assets import LAUNCHER_PY
from .managed_python_tool_model import (
    Blocked,
    EXIT_NO_UV,
    EXIT_NO_VERSION,
    EXIT_UNAVAILABLE,
    FIND_ARGS,
    LAUNCHERS_DIR,
    LEGACY_LAUNCHER_DIR,
    MANAGER,
    OWNER_FILE,
    OWNER_PREFIX,
    Published,
    RUNTIME_FILES,
    TOOL_UV_ENV,
    ToolSpec,
    _LAUNCHER_REF,
    _LEASE_DIR,
)
from . import managed_python_tool_env as _env


# --------------------------------------------------------------------------- #
# Launchers and assets (the shared entry directory is never overwritten blindly)
# --------------------------------------------------------------------------- #
def _shim_path(spec: ToolSpec, entry: str) -> Path:
    return spec.bin_dir / (entry + (".cmd" if _env._windows() else ""))


def _marker(spec: ToolSpec, entry: str) -> str:
    return f"{OWNER_PREFIX}: id={spec.name} root={spec.root} entry={entry}"


def _unavailable_message(spec: ToolSpec) -> str:
    return (
        f"agent-machines: {spec.name} needs a uv-managed Python matching '{spec.python}', which is "
        "not prepared on this machine; a launch never downloads or substitutes Python. "
        "Run agent-machines restore to prepare it."
    )


def _no_uv_message(spec: ToolSpec) -> str:
    return (
        f"agent-machines: {spec.name} needs uv on PATH to find its prepared uv-managed Python, and "
        "uv was not found; a launch never downloads or substitutes Python. Install uv or add it to "
        "PATH, then run agent-machines restore."
    )


def _cmd_echo(text: str) -> str:
    return text.replace("^", "^^").replace("<", "^<").replace(">", "^>")


def _shim_text(spec: ToolSpec, entry: str) -> str:
    """The launcher for one entry point: resolve, find the prepared interpreter, pin, run.

    No interpreter is recorded. Every start asks uv for the project's managed request with
    downloads, the network, config files and the selection environment off (the variables are
    cleared only for that lookup; the launcher scrubs them for the tool), then runs the stdlib
    launcher under it, which pins the generation and admits the slot before anything of the
    tool starts. The lookup counts only when uv exits 0 *and* prints exactly one absolute path to
    an existing file; anything else is "not prepared". Without uv on PATH it exits
    ``EXIT_NO_UV``; without a prepared interpreter, ``EXIT_UNAVAILABLE``.
    """
    root = str(spec.root)
    launcher = _launcher_id(spec)
    request = cast(str, spec.python)
    if _env._windows():
        clear = "".join(f'set "{name}="\r\n' for name in sorted(_SELECTION_ENV))
        return (
            "@echo off\r\n"
            f"rem {_marker(spec, entry)}\r\n"
            "setlocal EnableExtensions DisableDelayedExpansion\r\n"
            'set "AM_V="\r\n'
            f'set /p AM_V=<"{root}\\current-version"\r\n'
            f"if not defined AM_V (echo agent-machines: no active version of {spec.name} 1>&2 & "
            f"exit /b {EXIT_NO_VERSION})\r\n"
            # One uv from the PATH entries only (absolute ones, PATHEXT, PATH order; never the
            # working directory), as reconcile resolves it; the lookup and admission both use it.
            'set "AM_UV="\r\n'
            'set "AM_EXT=%PATHEXT%"\r\n'
            'if not defined AM_EXT set "AM_EXT=.COM;.EXE;.BAT;.CMD"\r\n'
            'for %%D in ("%PATH:;=" "%") do if not defined AM_UV call :am_dir "%%~D"\r\n'
            "if defined AM_UV goto am_find\r\n"
            f"echo {_cmd_echo(_no_uv_message(spec))} 1>&2\r\n"
            f"exit /b {EXIT_NO_UV}\r\n"
            ":am_find\r\n"
            'set "AM_PY="\r\n'
            'set "AM_OK="\r\n'
            'set "AM_N=0"\r\n'
            "setlocal\r\n"
            f"{clear}"
            # ``call`` reports uv's own exit status, so ":am-ok" is printed only when the lookup succeeded.
            f'for /f "usebackq delims=" %%P in (`call "%AM_UV%" {" ".join(FIND_ARGS)} "{request}" '
            '2^>nul ^&^& echo :am-ok`) do (if "%%P"==":am-ok" (set "AM_OK=1") else '
            '(set /a AM_N+=1 >nul & set "AM_PY=%%P"))\r\n'
            'endlocal & set "AM_PY=%AM_PY%" & set "AM_OK=%AM_OK%" & set "AM_N=%AM_N%"\r\n'
            "if not defined AM_OK goto am_missing\r\n"
            'if not "%AM_N%"=="1" goto am_missing\r\n'
            'if "%AM_PY:~1,2%"==":\\" goto am_check\r\n'
            'if not "%AM_PY:~0,2%"=="\\\\" goto am_missing\r\n'
            ":am_check\r\n"
            'if not exist "%AM_PY%" goto am_missing\r\n'
            # ``%%~aA`` is the attribute string; it starts with "d" for a directory.
            'set "AM_ATTR="\r\n'
            'for %%A in ("%AM_PY%") do set "AM_ATTR=%%~aA"\r\n'
            'if not defined AM_ATTR goto am_missing\r\n'
            'if /i "%AM_ATTR:~0,1%"=="d" goto am_missing\r\n'
            f'set "{TOOL_UV_ENV}=%AM_UV%"\r\n'
            f'"%AM_PY%" -I -B "{root}\\{LAUNCHERS_DIR}\\{launcher}\\launcher.py" "{root}" "%AM_V%" "{entry}" %*\r\n'
            "exit /b %ERRORLEVEL%\r\n"
            ":am_missing\r\n"
            f"echo {_cmd_echo(_unavailable_message(spec))} 1>&2\r\n"
            f"exit /b {EXIT_UNAVAILABLE}\r\n"
            # One PATH entry: only an absolute (drive or UNC) directory, its uv with PATHEXT, not a folder.
            ":am_dir\r\n"
            'set "AM_D=%~1"\r\n'
            "if not defined AM_D exit /b 0\r\n"
            'set "AM_D=%AM_D:/=\\%"\r\n'  # "C:/x" is as absolute as "C:\x" (as reconcile reads it)
            'if "%AM_D:~1,2%"==":\\" goto am_dir_abs\r\n'
            'if not "%AM_D:~0,2%"=="\\\\" exit /b 0\r\n'
            ":am_dir_abs\r\n"
            'if "%AM_D:~-1%"=="\\" set "AM_D=%AM_D:~0,-1%"\r\n'
            'for %%E in (%AM_EXT%) do if not defined AM_UV if exist "%AM_D%\\uv%%E" '
            'if not exist "%AM_D%\\uv%%E\\" set "AM_UV=%AM_D%\\uv%%E"\r\n'
            "exit /b 0\r\n"
        )
    quoted = shlex.quote(root)
    clear = " ".join(sorted(_SELECTION_ENV))
    return (
        "#!/bin/sh\n"
        f"# {_marker(spec, entry)}\n"
        f'v=$(head -n 1 {quoted}/current-version 2>/dev/null) || v=""\n'
        f'[ -n "$v" ] || {{ echo "agent-machines: no active version of {spec.name}" >&2; exit {EXIT_NO_VERSION}; }}\n'
        # One uv from the absolute PATH entries only (never the working directory), as reconcile
        # resolves it; the lookup and the launcher's admission both use it.
        'am_uv=""\n'
        "am_ifs=$IFS; IFS=:; set -f\n"
        'for am_d in $PATH; do case "$am_d" in /*) '
        'if [ -z "$am_uv" ] && [ -f "$am_d/uv" ] && [ -x "$am_d/uv" ]; then am_uv="$am_d/uv"; fi ;; '
        "esac; done\n"
        "IFS=$am_ifs; set +f\n"
        f'[ -n "$am_uv" ] || {{ echo {shlex.quote(_no_uv_message(spec))} >&2; exit {EXIT_NO_UV}; }}\n'
        f'py=$( (unset {clear}; exec "$am_uv" {" ".join(FIND_ARGS)} {shlex.quote(request)}) 2>/dev/null ) || py=""\n'
        'case "$py" in /*) ;; *) py="" ;; esac\n'
        "nl='\n'\n"
        'case "$py" in *"$nl"*) py="" ;; esac\n'
        f'[ -n "$py" ] && [ -f "$py" ] && [ -x "$py" ] || '
        f"{{ echo {shlex.quote(_unavailable_message(spec))} >&2; exit {EXIT_UNAVAILABLE}; }}\n"
        f'{TOOL_UV_ENV}=$am_uv; export {TOOL_UV_ENV}\n'
        f'exec "$py" -I -B {shlex.quote(f"{root}/{LAUNCHERS_DIR}/{launcher}/launcher.py")} {quoted} "$v" '
        f'{shlex.quote(entry)} "$@"\n'
    )


def _shim_state(spec: ToolSpec, entry: str) -> tuple[str, Path]:
    """``(state, path)``: absent | current | stale (ours, outdated) | foreign (never touched)."""
    path = _shim_path(spec, entry)
    shadows = [spec.bin_dir / (entry + ext) for ext in (".exe", ".com", ".bat")] if _env._windows() else []
    for other in shadows:
        if os.path.lexists(other):
            return "foreign", other  # a legacy launcher that PATHEXT would run before ours
    if not os.path.lexists(path):
        return "absent", path
    if path.is_symlink() or not path.is_file():
        return "foreign", path
    try:
        text = path.read_bytes().decode("utf-8")  # bytes: text mode would fold the CRLF the shim is written with
    except (OSError, UnicodeError):
        return "foreign", path
    if _marker(spec, entry) not in text:
        return "foreign", path
    return ("current" if text == _shim_text(spec, entry) else "stale"), path


def _asset_contents(spec: ToolSpec) -> dict[str, bytes]:
    """The stdlib launcher and its runtime helpers (no interpreter record), by file name."""
    scripts = spec.scripts or _env._scripts_dir()
    contents = {name: (scripts / name).read_bytes() for name in RUNTIME_FILES}
    contents["launcher.py"] = LAUNCHER_PY.replace(
        "__SELECTION_ENV__", json.dumps(sorted(_SELECTION_ENV)),
    ).replace("__TOOL_UV_ENV__", TOOL_UV_ENV).encode("utf-8")
    return contents


def _launcher_id(spec: ToolSpec, contents: dict[str, bytes] | None = None) -> str:
    """The content id of the launcher directory: a launcher generation names exactly its own."""
    contents = _asset_contents(spec) if contents is None else contents
    digest = hashlib.sha256()
    for name in sorted(contents):
        digest.update(name.encode("utf-8") + b"\0" + hashlib.sha256(contents[name]).digest())
    return digest.hexdigest()[:16]


def _assets(spec: ToolSpec) -> dict[Path, bytes]:
    """The launcher directory this build's launchers name, and what it holds."""
    contents = _asset_contents(spec)
    directory = spec.root / LAUNCHERS_DIR / _launcher_id(spec, contents)
    return {directory / name: data for name, data in contents.items()}


def _launcher_ref(text: bytes | str) -> str | None:
    """The launcher directory (relative to the install root) that a launcher's text runs."""
    if isinstance(text, bytes):
        text = text.decode("utf-8", "replace")
    found = _LAUNCHER_REF.search(text)
    return found.group(1).replace("\\", "/") if found else None


def _launcher_text(path: Path) -> str | None:
    """The text at ``path`` if a launcher could be there; ``None`` when nothing of ours can be.

    ``OSError`` when it cannot be checked (it may still be a launcher of ours).
    """
    try:
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return None
        return path.read_bytes().decode("utf-8", "replace")
    except (FileNotFoundError, NotADirectoryError):
        return None


def _launcher_refs(spec: ToolSpec) -> tuple[set[str], set[str], set[str], bool]:
    """``(refs, launchers, pinned, complete)`` over every launcher this install published.

    The candidates are this install's recorded launcher paths (in any ``bin_dir`` it has used)
    and the files in the current ``bin_dir``. ``refs`` are the launcher directories the ones
    carrying this install's marker still run, including launchers of entry points no longer
    declared; ``launchers`` are their paths, plus recorded ones that could not be checked.
    ``pinned`` are the launcher directories an older record left unaccounted for (never
    collected). ``complete`` is false when a recorded launcher (or the record itself) could not
    be checked, so the caller cannot know what it still runs and must collect nothing.
    """
    prefix = f"{OWNER_PREFIX}: id={spec.name} root={spec.root} entry="
    refs: set[str] = set()
    launchers: set[str] = set()
    pinned: set[str] = set()
    complete = True
    try:
        recorded_paths, pinned = _recorded_launchers(spec)
        recorded = [Path(value) for value in sorted(recorded_paths)]
    except (OSError, ValueError):
        recorded, complete = [], False
    try:
        listed = list(spec.bin_dir.iterdir())
    except OSError:  # every launcher this install writes is recorded before it is published
        listed = []
    seen: set[str] = set()
    for path, is_recorded in [(p, True) for p in recorded] + [(p, False) for p in listed]:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        try:
            text = _launcher_text(path)
        except OSError:
            if is_recorded:
                complete = False
                launchers.add(str(path))  # kept on record until it can be checked
            continue
        if text is None or prefix not in text:
            continue  # gone, or replaced by something that is not ours
        launchers.add(str(path))
        ref = _launcher_ref(text)
        if ref is None:
            complete = False  # ours, but what it runs cannot be read
        else:
            refs.add(ref)
    return refs, launchers, pinned, complete


def _collect_launchers(spec: ToolSpec, keep: set[str]) -> None:
    """Remove launcher directories that no launcher of this install references (under the lease)."""
    launchers = spec.root / LAUNCHERS_DIR
    candidates = [spec.root / LEGACY_LAUNCHER_DIR]
    if launchers.is_dir():
        candidates += sorted(launchers.iterdir())
    for path in candidates:
        if path.relative_to(spec.root).as_posix() in keep or path.is_symlink() or not path.is_dir():
            continue
        shutil.rmtree(path, ignore_errors=True)


def _assets_current(spec: ToolSpec) -> bool:
    try:
        return all(p.is_file() and p.read_bytes() == data for p, data in _assets(spec).items())
    except OSError:
        return False


def _atomic_write(path: Path, data: bytes, *, executable: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and not _env._windows():
            os.chmod(name, 0o755)
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


def _write_assets(spec: ToolSpec) -> Path | None:
    """Write this build's launcher directory beside any other; the directory if this call created it.

    An existing directory of the same content id is completed in place (same content, so a launcher
    already using it sees no change); one this call created is removed again if writing it fails.
    """
    assets = _assets(spec)
    directory = next(iter(assets)).parent
    fresh = not os.path.lexists(directory)
    try:
        for path, data in assets.items():
            if not (path.is_file() and path.read_bytes() == data):
                _atomic_write(path, data)
    except BaseException:
        if fresh:
            shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory if fresh else None


def _create_exclusive(path: Path, data: bytes, *, executable: bool = False) -> None:
    """Publish ``data`` at ``path`` only if nothing exists there; ``FileExistsError`` otherwise.

    The content is written to a temporary file first and then linked/renamed into place with an
    operation that fails rather than replaces, so of two racing creators exactly one wins and the
    other changes nothing. (A filesystem without hard links falls back to an exclusive create.)
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if executable and not _env._windows():
            os.chmod(name, 0o755)
        if _env._windows():
            os.rename(name, path)  # fails if ``path`` exists (never replaces)
            return
        try:
            os.link(name, path)  # fails with FileExistsError if ``path`` exists
        except FileExistsError:
            raise
        except OSError:  # no hard links here: an exclusive create, not atomic in its content
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            fd = os.open(path, flags, 0o755 if executable else 0o644)  # FileExistsError: someone else won
            try:
                with os.fdopen(fd, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            except BaseException:
                path.unlink(missing_ok=True)  # never leave a partial launcher at the final path
                raise
    finally:
        Path(name).unlink(missing_ok=True)


def _write_shims(spec: ToolSpec) -> Published:
    """Publish every launcher (all of them, or none: a failure undoes what this call wrote)."""
    done = Published()
    try:
        for entry in spec.entry_points:
            state, path = _shim_state(spec, entry)  # re-checked at write time
            if state == "foreign":
                raise Blocked(f"{path} is not owned by this install; it was left untouched")
            if state == "current":
                continue
            data = _shim_text(spec, entry).encode("utf-8")
            if state == "absent":
                try:
                    _create_exclusive(path, data, executable=True)
                except FileExistsError:
                    raise Blocked(
                        f"{path} was created by another install while this one was publishing it; "
                        "it was left untouched"
                    ) from None
                done.created[path] = entry
            else:  # stale: ours and outdated, so replaced (this root is serialized by its lease)
                done.replaced[path] = (entry, path.read_bytes())
                _atomic_write(path, data, executable=True)
    except BaseException:
        _undo_shims(spec, done)
        raise
    return done


def _undo_shims(spec: ToolSpec, done: Published) -> None:
    """Put the shared launcher directory back: created launchers removed, replaced ones restored.

    A file is touched only while it still carries this install's marker.
    """
    for path, entry in done.created.items():
        if _shim_state(spec, entry)[0] in {"current", "stale"}:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    for path, (entry, old) in done.replaced.items():
        if _shim_state(spec, entry)[0] in {"current", "stale"}:
            try:
                _atomic_write(path, old, executable=True)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# Install-root ownership
# --------------------------------------------------------------------------- #
def _owner_record(spec: ToolSpec) -> bytes:
    return json.dumps({"schema": 1, "manager": MANAGER, "id": spec.name}, sort_keys=True).encode("utf-8")


def _check_owner(spec: ToolSpec) -> bool:
    """``True`` when the install root already carries this tool's ownership record.

    ``False`` when it is free to claim (absent, empty or holding only lease files). ``Blocked``
    for anything else, before any change: a root that is not a directory, is unreadable, is
    non-empty without a record, or records another manager or id.
    """
    root = spec.root
    if not os.path.lexists(root):
        return False
    if not root.is_dir():
        raise Blocked(f"{root} exists and is not a directory, so it cannot be this tool's install root")
    marker = root / OWNER_FILE
    try:
        record = json.loads(marker.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        try:
            names = [entry.name for entry in root.iterdir()]
        except OSError as exc:
            raise Blocked(f"cannot inspect {root}: {exc}") from exc
        if all(_LEASE_DIR.fullmatch(name) for name in names):
            return False
        raise Blocked(
            f"{root} is not empty and is not an install root of '{spec.name}' (no {OWNER_FILE}). "
            "Nothing was changed; choose another install_root or remove it."
        )
    except (OSError, ValueError) as exc:
        raise Blocked(f"{marker} is unreadable ({exc}); {root} was not used and nothing was changed") from exc
    if isinstance(record, dict) and record.get("manager") == MANAGER and record.get("id") == spec.name:
        return True
    owner = record.get("id") if isinstance(record, dict) else None
    raise Blocked(
        f"{root} belongs to another install ({owner!r}), not '{spec.name}'. "
        "Nothing was changed; give each tool its own install_root."
    )


def _claim_owner(spec: ToolSpec) -> None:
    """Record this tool as the root's owner (under the reconcile lease, before any other write).

    A fresh root has published no launcher yet, so its (empty) launcher list is complete.
    """
    _record_launchers(spec, set(), set())


def _launcher_dirs(spec: ToolSpec) -> set[str]:
    """The launcher directories now in the install root (relative to it)."""
    found = {LEGACY_LAUNCHER_DIR} if (spec.root / LEGACY_LAUNCHER_DIR).is_dir() else set()
    launchers = spec.root / LAUNCHERS_DIR
    if launchers.is_dir():
        found |= {f"{LAUNCHERS_DIR}/{path.name}" for path in launchers.iterdir() if path.is_dir()}
    return found


def _recorded_launchers(spec: ToolSpec) -> tuple[set[str], set[str]]:
    """``(launchers, pinned)``: the absolute launcher paths this install has published, in every
    ``bin_dir`` it has used, and the launcher directories that are never collected.

    A record without a launcher list (written before launcher paths were recorded) or with a
    relative path cannot say which launchers still run which directory: every launcher directory
    present then is pinned, and only directories written after that are ever collected.
    ``OSError``/``ValueError`` when the record cannot be read: nothing is known then.
    """
    record = json.loads((spec.root / OWNER_FILE).read_bytes().decode("utf-8"))
    if not isinstance(record, dict):
        raise ValueError(f"{spec.root / OWNER_FILE} is not an ownership record")
    value, pinned = record.get("launchers"), record.get("pinned_launchers", [])
    for entries in ([] if value is None else value, pinned):
        if not isinstance(entries, list) or not all(isinstance(item, str) for item in entries):
            raise ValueError(f"{spec.root / OWNER_FILE} has no valid launcher list")
    if value is None or not all(os.path.isabs(item) for item in value):  # references unknown
        return {item for item in value or [] if os.path.isabs(item)}, set(pinned) | _launcher_dirs(spec)
    return set(value), set(pinned)


def _record_launchers(spec: ToolSpec, launchers: set[str], pinned: set[str]) -> None:
    """Replace the launcher list (and pinned directories) in the ownership record (under the
    reconcile lease)."""
    record = json.loads(_owner_record(spec))
    record["launchers"] = sorted(launchers)
    if pinned:
        record["pinned_launchers"] = sorted(pinned)
    _atomic_write(spec.root / OWNER_FILE, json.dumps(record, sort_keys=True).encode("utf-8"))
