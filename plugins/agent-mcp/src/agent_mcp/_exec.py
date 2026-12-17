"""Cross-platform executable resolution for child-process spawns.

Python's ``asyncio.create_subprocess_exec`` (and the ``CreateProcess`` it calls
on Windows) only auto-appends ``.exe`` when locating a bare command name -- it
does *not* consult ``PATHEXT``. So a command that exists only as a
``.cmd``/``.bat`` shim raises ``FileNotFoundError`` even though it is on ``PATH``
and runs fine from a shell. This bites two common bridge inputs on Windows:

* upstream stdio servers launched via ``npx`` (ships as ``npx.cmd``), and
* ``command``-kind auth that shells out to a ``.cmd`` binstub such as a
  a ``vault``-style ``vault.cmd`` credential printer.

``shutil.which`` *is* ``PATHEXT``-aware, so resolving ``argv[0]`` to its full
path before spawning fixes ``.cmd``/``.bat`` shims uniformly. On POSIX this is a
harmless normalization (it yields the same absolute path the OS would have
found). If resolution fails, the original ``argv[0]`` is kept so the caller's
existing ``FileNotFoundError`` handling still fires with the original name.

**Windows arg fidelity (the ``cli`` transport).** A ``.cmd``/``.bat`` shim is a
batch script: ``cmd.exe`` re-parses the forwarded ``%*``, so metacharacters
(``&``, ``|``, ``%``, ``^``, quotes) and even a Unicode dash in flag position get
mangled or drop out. For a transport that binds *arbitrary tool arguments* into
an argv, that is corruption. :func:`resolve_spawn` therefore prefers a sibling
``.ps1`` (PowerShell receives its arguments as a faithful ``@args`` array) and
invokes it via ``pwsh -NoProfile -File``, falling back to the ``.cmd`` only as a
last resort. The stdio-MCP path keeps using :func:`resolve_argv` unchanged -- it
launches ``npx``-style servers and needs stdin streaming, which a ``.ps1`` shim
does not reliably provide.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Sequence

from agent_procutil import no_window_flags

_STDLIB_WHICH = shutil.which


def no_window_creationflags() -> int:
    """Windows ``creationflags`` to spawn a child with **no console window**.

    ``CREATE_NO_WINDOW`` on Windows, ``0`` elsewhere -- the standard suppression
    for a piped child subprocess, so an upstream MCP server (``npx`` ->
    ``cmd.exe``, ``node``, ``python``) never flashes a console window per bridge.
    A name-stable wrapper for the transports; delegates to the shared
    :func:`agent_procutil.no_window_flags` so the exact flag can't drift.
    """
    return no_window_flags()



def _which(name: str, path: str | None = None) -> str | None:
    if path is None:
        return shutil.which(name)
    # On Windows (Python 3.11), shutil.which() implicitly searches CWD for bare
    # command names even when an explicit sanitized PATH is supplied. Search only
    # the supplied directories when looking up a bare command on Windows.
    if os.name == "nt" and not os.path.dirname(name) and shutil.which is _STDLIB_WHICH:
        exts = [ext.lower() for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.pathsep) if ext]
        lower_name = name.lower()
        has_ext = any(lower_name.endswith(ext) for ext in exts)
        for directory in path.split(os.pathsep):
            if not directory:
                continue
            candidates = [name] if has_ext else [f"{name}{ext}" for ext in exts]
            for cand_name in candidates:
                candidate = os.path.join(directory, cand_name)
                if os.path.isfile(candidate):
                    return candidate
        return None
    try:
        return shutil.which(name, path=path)
    except TypeError:
        return shutil.which(name)


def resolve_argv(argv: Sequence[str], *, path: str | None = None) -> list[str]:
    """Return ``argv`` with ``argv[0]`` resolved to a full executable path.

    Uses :func:`shutil.which` (``PATHEXT``-aware on Windows) so ``.cmd``/``.bat``
    shims resolve. If the command cannot be found, ``argv`` is returned
    unchanged so the spawn raises its normal ``FileNotFoundError``.
    """
    out = list(argv)
    if not out:
        return out
    resolved = _which(out[0], path=path)
    if resolved:
        out[0] = resolved
    return out


def _find_ps1_on_path(name: str, *, path: str | None = None) -> str | None:
    """Return the full path of a ``<name>.ps1`` on ``PATH``, or ``None``.

    ``.ps1`` is not in ``PATHEXT`` (and isn't directly executable), so
    :func:`shutil.which` never returns one; we search ``PATH`` explicitly. An
    ``argv[0]`` that already ends in ``.ps1`` is honored directly.
    """
    if name.lower().endswith(".ps1"):
        return name if os.path.isfile(name) else None
    # A path-qualified command: look only next to it.
    head, tail = os.path.split(name)
    if head:
        cand = name + ".ps1"
        return cand if os.path.isfile(cand) else None
    dirs = (path if path is not None else os.environ.get("PATH", "")).split(os.pathsep)
    for d in dirs:
        if not d:
            continue
        cand = os.path.join(d, f"{tail}.ps1")
        if os.path.isfile(cand):
            return cand
    return None


def resolve_spawn(
    argv: Sequence[str],
    *,
    is_windows: bool | None = None,
    path: str | None = None,
    pwsh: str | None = None,
) -> list[str]:
    """Resolve ``argv`` for an arg-faithful subprocess spawn (the ``cli`` path).

    On Windows, prefer a sibling ``.ps1`` (invoked via ``pwsh``/``powershell``
    ``-NoProfile -File``) so forwarded arguments are not re-parsed by ``cmd.exe``;
    fall back to :func:`resolve_argv` (which finds a ``.cmd``/``.exe`` via
    ``PATHEXT``) only when no ``.ps1`` or PowerShell host is available. On POSIX
    this is exactly :func:`resolve_argv`.

    The keyword args are injection seams for testing; in normal use they default
    to the live platform, ``PATH``, and an auto-detected PowerShell host.
    """
    out = list(argv)
    if not out:
        return out
    if is_windows is None:
        is_windows = os.name == "nt"
    if not is_windows:
        return resolve_argv(out, path=path)

    ps1 = _find_ps1_on_path(out[0], path=path)
    if ps1:
        host = pwsh or _which("pwsh", path=path) or _which("powershell", path=path)
        if host:
            return [host, "-NoProfile", "-ExecutionPolicy", "Bypass",
                    "-File", ps1, *out[1:]]
    # Last resort: a .cmd/.exe via PATHEXT (may mangle args -- see module docs).
    return resolve_argv(out, path=path)


def expand_python_token(argv: list[str]) -> list[str]:
    """Expand the ``${python}`` token in ``argv`` to agent-mcp's own interpreter.

    Public reuse point for a config surface that accepts a bare ``command`` but
    has no bridge-file ``base_dir`` to resolve the sibling ``${config_dir}``
    token against -- e.g. the ``transform``/``storage`` decorators' own
    ``command:`` option. Gives every command-accepting config location the
    same cross-platform interpreter token as ``server.command``/
    ``auth.command`` (see ``config._expand_command_vars``), so an author never
    has to hardcode a bare ``python``/``python3`` that may not even be the
    interpreter running agent-mcp, let alone resolve correctly on every OS.
    Imported locally to avoid a module-load-time dependency on :mod:`.config`.
    """
    from .config import _expand_command_vars

    return _expand_command_vars(argv, base_dir=None)
