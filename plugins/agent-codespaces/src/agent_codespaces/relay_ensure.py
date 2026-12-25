"""Host credential-relay port discovery and on-demand ``agent-bridge`` ensure.

Resolves the active ``agent-bridge`` state directory across explicit overrides,
same-cell ``COPILOT_EXTENSIONS_CONTEXT`` installations, sibling application
footprints, and the legacy ``~/.agent-bridge`` root, and starts ``agent-bridge``
automatically before CodeSpace connect when the host credential relay is not
listening.
"""

from __future__ import annotations

import asyncio
import codecs
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import JobHandle, no_window_kwargs, spawn_sync_in_kill_on_close_job

from . import worktrees
from ._peer_launch import ContextRefused, launch_prefix
from .config import _runtime_dir

log = logging.getLogger("agent-codespaces")

_LEGACY_BRIDGE_DIRNAME = ".agent-bridge"  # marketplace-isolation: allow registry
_ELEVATED_SUBDIR = "elevated"
_ENV_SCRUB = frozenset({
    "PYTHONHOME",
    "PYTHONPATH",
    "VIRTUAL_ENV",
    "__PYVENV_LAUNCHER__",
})
_DEFAULT_ENSURE_TIMEOUT = 45.0
_DEFAULT_ENSURE_POLL = 2.0


def _normalize_bridge_root(path: Path) -> Path:
    expanded = path.expanduser()
    if expanded.name.casefold() == _ELEVATED_SUBDIR:
        return expanded.parent
    return expanded


def _path_key(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    unique: list[Path] = []
    for path in paths:
        key = _path_key(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def _explicit_bridge_override() -> Path | None:
    cfg_override = os.environ.get("AGENT_BRIDGE_CONFIG_DIR", "").strip()
    if cfg_override:
        return _normalize_bridge_root(Path(cfg_override))
    install_override = os.environ.get("AGENT_BRIDGE_INSTALL_DIR", "").strip()
    if install_override:
        return _normalize_bridge_root(Path(install_override))
    return None


def bridge_config_dirs() -> list[Path]:
    """Candidate primary ``agent-bridge`` config/state directories in priority order.

    An explicit ``AGENT_BRIDGE_CONFIG_DIR`` or ``AGENT_BRIDGE_INSTALL_DIR``
    override is honored exclusively so isolated callers and tests never read
    unrelated state roots. Under an explicit installation context without an
    override, discovery stays strictly bound to the same-cell Bridge root and
    never falls through to unrelated legacy or sibling footprints.
    """
    override = _explicit_bridge_override()
    if override is not None:
        return [override]

    if worktrees.explicit_context():
        try:
            own = worktrees.validate_context()
        except (ContextRefused, OSError, ValueError):
            return []
        if own is not None and isinstance(own.get("cellRoot"), str):
            return [Path(own["cellRoot"]) / "plugins" / "agent-bridge"]
        return []

    candidates: list[Path] = []
    runtime = _runtime_dir()
    if (
        runtime.name == "agent-codespaces"
        and runtime.parent.name == "apps"
        and runtime.parent.parent != runtime.parent
    ):
        candidates.append(runtime.parent / "agent-bridge")

    agent_home = os.environ.get("AGENT_HOME", "").strip()
    home = Path(agent_home).expanduser() if agent_home else Path.home()
    candidates.append(home / _LEGACY_BRIDGE_DIRNAME)
    return _dedupe_paths(candidates)


def _read_port_file(path: Path) -> int | None:
    try:
        txt = path.read_text(encoding="utf-8").strip()
        port = int(txt) if txt else 0
    except (OSError, ValueError):
        return None
    return port if 1 <= port <= 65535 else None


def published_live_relay_port() -> int | None:
    """Read the live credential-relay port published by ``agent-bridge``.

    When multiple candidate footprints exist, prefers the first port that is
    currently listening on loopback, falling back to the first valid published
    port in priority order.
    """
    from .relay_launch import relay_listening

    dirs = bridge_config_dirs()
    parsed: list[int] = []
    for base in dirs:
        port = _read_port_file(base / "relay-port")
        if port is not None:
            parsed.append(port)
    if not parsed:
        return None
    if len(dirs) == 1 or len(parsed) == 1:
        return parsed[0]
    for port in parsed:
        if relay_listening(port):
            return port
    return parsed[0]


def resolve_relay_port_with_source(config: Any) -> tuple[int | None, str]:
    """Return ``(port, source)`` where source is ``published``, ``configured``, or ``none``."""
    published = published_live_relay_port()
    if published:
        return published, "published"
    try:
        configured = int(getattr(config.credentials, "relay_port", 0) or 0)
    except (TypeError, ValueError):
        configured = 0
    if configured > 0:
        return configured, "configured"
    return None, "none"


_POSIX_ROOT_ASSIGN_RE = re.compile(r"""(?:^|\n)[ \t]*_root=(.+?)(?=\r?\n|$)""")
_PS_ROOT_ASSIGN_RE = re.compile(r"""(?:^|\n)[ \t]*\$_root[ \t]*=[ \t]*(.+?)(?=\r?\n|$)""")
_BAT_ROOT_ASSIGN_RE = re.compile(
    r"""(?:^|\n)[ \t]*set[ \t]+"?AGENT_BRIDGE_INSTALL_DIR=([^"\r\n]+)"?""",
    re.IGNORECASE,
)


class _UnresolvableShimRoot:
    """Sentinel for a root-pinning shim whose pinned path cannot be verified."""


_UNRESOLVABLE_SHIM_ROOT = _UnresolvableShimRoot()


def _powershell_bridge_shim() -> str | None:
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = entry.strip().strip('"')
        if cleaned:
            candidate = Path(cleaned) / "agent-bridge.ps1"
            if candidate.is_file():
                return str(candidate)
    return None


def _python_relpath() -> Path:
    return Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"


def _launcher_for_root(root: Path) -> list[str] | None:
    """Resolve an isolated direct Python launcher inside a selected Bridge root."""
    rel = _python_relpath()
    try:
        ver = (root / "current-version").read_text(encoding="utf-8-sig").strip()
    except OSError:
        ver = ""
    if ver and "/" not in ver and "\\" not in ver and ver not in {".", ".."}:
        for slot in (root / "versions" / ver / ".venv" / rel, root / "versions" / ver / rel):
            if slot.is_file():
                return [str(slot), "-I", "-m", "agent_bridge"]
    for venv in (root / "venv" / rel, root / ".venv" / rel):
        if venv.is_file():
            return [str(venv), "-I", "-m", "agent_bridge"]
    return None


def _decode_posix_root_rhs(rhs: str) -> str | None:
    """Parse one POSIX ``_root=...`` value (including bash ``printf %q``) without execution."""
    text = rhs.strip()
    if not text:
        return None
    if text.startswith("$'") and text.endswith("'") and len(text) >= 3:
        inner = text[2:-1]
        try:
            return codecs.decode(inner, "unicode_escape")
        except Exception:
            return None
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError:
        return None
    return tokens[0] if len(tokens) == 1 else None


def _decode_ps_root_rhs(rhs: str) -> str | None:
    text = rhs.strip()
    if len(text) >= 2 and text[0] == "'" and text[-1] == "'":
        return text[1:-1].replace("''", "'")
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1]
    return None


def _expand_literal_root(value: str | None) -> Path | _UnresolvableShimRoot:
    if not value:
        return _UNRESOLVABLE_SHIM_ROOT
    home = str(Path.home())
    expanded = (
        value.replace("$HOME", home)
        .replace("${HOME}", home)
        .replace("%USERPROFILE%", home)
        .replace("$env:USERPROFILE", home)
    )
    if any(marker in expanded for marker in ("$", "%", "`")):
        return _UNRESOLVABLE_SHIM_ROOT
    return _normalize_bridge_root(Path(expanded))


def _shim_pinned_root(binary: str) -> Path | _UnresolvableShimRoot | None:
    """Extract a hardcoded Bridge root from a generated binstub shim, if any.

    Returns ``None`` when the binary is not a root-pinning shim, a ``Path``
    when the pinned root resolves cleanly, or ``_UNRESOLVABLE_SHIM_ROOT`` when
    a root assignment is present but cannot be proven to match a target root.
    """
    try:
        raw = Path(binary).read_bytes()[:8192]
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    text = raw.decode("utf-8", errors="ignore")
    if (match := _POSIX_ROOT_ASSIGN_RE.search(text)) is not None:
        return _expand_literal_root(_decode_posix_root_rhs(match.group(1)))
    if (match := _PS_ROOT_ASSIGN_RE.search(text)) is not None:
        return _expand_literal_root(_decode_ps_root_rhs(match.group(1)))
    if (match := _BAT_ROOT_ASSIGN_RE.search(text)) is not None:
        return _expand_literal_root(match.group(1).strip())
    path = Path(binary)
    if path.suffix.lower() in {".cmd", ".bat"}:
        sibling_ps1 = path.with_suffix(".ps1")
        if sibling_ps1.is_file():
            return _shim_pinned_root(str(sibling_ps1))
    return None


def _normalize_child_env(selected_root: Path | None) -> dict[str, str]:
    """Scrub caller venv vars and normalize Bridge root overrides to the primary dir."""
    env = {k: v for k, v in os.environ.items() if k not in _ENV_SCRUB}
    for var in ("AGENT_BRIDGE_CONFIG_DIR", "AGENT_BRIDGE_INSTALL_DIR"):
        raw = env.get(var, "").strip()
        if raw:
            env[var] = str(_normalize_bridge_root(Path(raw)))
    if selected_root is not None:
        normalized = str(_normalize_bridge_root(selected_root))
        env["AGENT_BRIDGE_CONFIG_DIR"] = normalized
        env["AGENT_BRIDGE_INSTALL_DIR"] = normalized
    return env


def _wrap_path_binary(binary: str) -> list[str]:
    if os.name == "nt" and Path(binary).suffix.lower() == ".ps1":
        host = (
            Path(os.environ.get("SystemRoot", r"C:\Windows"))
            / "System32"
            / "WindowsPowerShell"
            / "v1.0"
            / "powershell.exe"
        )
        return [
            str(host), "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", binary,
        ]
    return [binary]


def _bridge_cli_command() -> tuple[list[str], dict[str, str]] | None:
    """Resolve the selected ``agent-bridge`` CLI prefix and scrubbed environment."""
    override = _explicit_bridge_override()
    if worktrees.explicit_context():
        try:
            own = worktrees.validate_context()
        except (ContextRefused, OSError, ValueError):
            return None
        if own is None or not isinstance(own.get("cellRoot"), str):
            return None
        peer_root = Path(own["cellRoot"]) / "plugins" / "agent-bridge"
        if override is not None and _path_key(override) != _path_key(peer_root):
            log.warning(
                "Refusing automatic agent-bridge ensure: explicit Bridge directory "
                "override (%s) conflicts with active installation context (%s)",
                override, peer_root,
            )
            return None
        if peer_root.exists() or peer_root.is_symlink():
            prefix = launch_prefix(
                "agent-codespaces",
                Path(own["pluginRoot"]),
                os.environ["COPILOT_EXTENSIONS_CONTEXT"],
                "agent-bridge",
            )
            return prefix, _normalize_child_env(None)
        return None

    dirs = bridge_config_dirs()
    selected_root = dirs[0] if dirs else None
    for root in dirs:
        direct = _launcher_for_root(root)
        if direct is not None:
            return direct, _normalize_child_env(root)

    binary = shutil.which("agent-bridge")
    if not binary and os.name == "nt":
        binary = _powershell_bridge_shim()
    if not binary:
        return None
    pinned = _shim_pinned_root(binary)
    if pinned is _UNRESOLVABLE_SHIM_ROOT:
        log.warning(
            "Refusing automatic agent-bridge ensure: PATH shim (%s) pins an "
            "unresolvable Bridge root",
            binary,
        )
        return None
    if (
        isinstance(pinned, Path)
        and selected_root is not None
        and _path_key(pinned) != _path_key(selected_root)
    ):
        log.warning(
            "Refusing automatic agent-bridge ensure: PATH shim (%s) targets %s "
            "instead of selected Bridge root %s",
            binary, pinned, selected_root,
        )
        return None
    return _wrap_path_binary(binary), _normalize_child_env(selected_root)


def _ensure_disabled() -> bool:
    return (
        os.environ.get("AGENT_BRIDGE_NO_ENSURE") == "1"
        or os.environ.get("AGENT_CODESPACES_NO_BRIDGE_ENSURE") == "1"
    )


def _spawn_contained_ensure(
    argv: list[str], env: dict[str, str],
) -> tuple[subprocess.Popen[bytes], JobHandle | None]:
    """Start the ensure CLI inside a kill-on-close process boundary that allows
    detached daemons to break away while keeping wrapper/child trees contained."""
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "env": env,
        **no_window_kwargs(),
    }
    if os.name != "nt":
        kwargs["start_new_session"] = True
    return spawn_sync_in_kill_on_close_job(
        argv, allow_breakaway=True, **kwargs,
    )


def _settle_ensure_process(
    proc: subprocess.Popen[bytes], job: JobHandle | None, *, force: bool,
) -> None:
    """Terminate (when ``force``) and settle the non-detached ensure process tree."""
    try:
        if force:
            if job is not None:
                try:
                    job.terminate_and_wait(2.0)
                except Exception:
                    job.close()
            elif sys.platform != "win32":
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, PermissionError, OSError):
                    pass
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass
            else:
                try:
                    proc.kill()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(timeout=2.0)
                except (OSError, subprocess.TimeoutExpired):
                    pass
    finally:
        if job is not None:
            job.close()


def ensure_bridge_credential_relay(
    config: Any,
    *,
    timeout: float = _DEFAULT_ENSURE_TIMEOUT,
    poll_after: float = _DEFAULT_ENSURE_POLL,
    listening_fn: Callable[[int], bool] | None = None,
) -> tuple[int | None, bool]:
    """Ensure the host ``agent-bridge`` daemon and credential relay are listening."""
    from .relay_launch import relay_listening

    check_listening = listening_fn or relay_listening
    port, _source = resolve_relay_port_with_source(config)
    if port is not None and check_listening(port):
        return port, True
    if _ensure_disabled():
        return port, False

    resolved_cli = _bridge_cli_command()
    if resolved_cli is None:
        return port, False
    prefix, env = resolved_cli
    budget = max(0.0, float(timeout))
    deadline = time.monotonic() + budget
    if budget > 0:
        try:
            subprocess.run(
                [*prefix, "service", "start"],
                capture_output=True,
                text=True,
                timeout=budget,
                env=env,
                **no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError, ContextRefused) as exc:
            log.debug("Automatic agent-bridge ensure failed: %s", exc)

    poll_deadline = min(deadline, time.monotonic() + max(0.0, poll_after))
    while True:
        port, _source = resolve_relay_port_with_source(config)
        if port is not None and check_listening(port):
            return port, True
        remaining = poll_deadline - time.monotonic()
        if remaining <= 0:
            return port, False
        time.sleep(min(0.2, remaining))


async def ensure_bridge_credential_relay_async(
    config: Any,
    *,
    timeout: float | None = None,
    poll_after: float = _DEFAULT_ENSURE_POLL,
    listening_fn: Callable[[int], bool] | None = None,
) -> tuple[int | None, bool]:
    """Cancellable async counterpart of :func:`ensure_bridge_credential_relay`.

    Contains the non-detached ensure wrapper and its CLI children in a Windows
    ``KILL_ON_JOB_CLOSE | BREAKAWAY_OK`` Job (or POSIX process group) so
    cancellation or timeout settles the whole non-detached tree while allowing
    any already-spawned detached Bridge daemon to survive.
    """
    from .relay_launch import relay_listening

    check_listening = listening_fn or relay_listening
    port, _source = resolve_relay_port_with_source(config)
    if port is not None and check_listening(port):
        return port, True
    if _ensure_disabled():
        return port, False

    resolved_cli = _bridge_cli_command()
    if resolved_cli is None:
        return port, False
    prefix, env = resolved_cli
    budget = (
        min(float(timeout), _DEFAULT_ENSURE_TIMEOUT)
        if timeout is not None and timeout > 0
        else _DEFAULT_ENSURE_TIMEOUT
    )
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0.0, budget)
    proc: subprocess.Popen[bytes] | None = None
    job: JobHandle | None = None
    wait_task: asyncio.Task[int] | None = None
    try:
        remaining = deadline - loop.time()
        if remaining > 0:
            proc, job = _spawn_contained_ensure([*prefix, "service", "start"], env)
            wait_task = asyncio.create_task(asyncio.to_thread(proc.wait))
            await asyncio.wait_for(asyncio.shield(wait_task), timeout=remaining)
            _settle_ensure_process(proc, job, force=False)
            proc, job = None, None
    except asyncio.CancelledError:
        if proc is not None:
            _settle_ensure_process(proc, job, force=True)
            proc, job = None, None
        if wait_task is not None and not wait_task.done():
            try:
                await asyncio.wait_for(wait_task, timeout=2.0)
            except BaseException:
                pass
        raise
    except (asyncio.TimeoutError, TimeoutError):
        if proc is not None:
            _settle_ensure_process(proc, job, force=True)
            proc, job = None, None
        if wait_task is not None and not wait_task.done():
            try:
                await asyncio.wait_for(wait_task, timeout=2.0)
            except BaseException:
                pass
    except (OSError, ContextRefused) as exc:
        log.debug("Automatic agent-bridge ensure failed: %s", exc)
    finally:
        if proc is not None:
            _settle_ensure_process(proc, job, force=proc.poll() is None)

    poll_deadline = min(deadline, loop.time() + max(0.0, poll_after))
    while True:
        port, _source = resolve_relay_port_with_source(config)
        if port is not None and check_listening(port):
            return port, True
        remaining = poll_deadline - loop.time()
        if remaining <= 0:
            return port, False
        await asyncio.sleep(min(0.2, remaining))


def _finalize_prepared_relay_port(
    config: Any,
    codespace_name: str,
    ensured_port: int | None,
    is_live: bool,
    *,
    effective_port_fn: Callable[[Any], int],
    listening_fn: Callable[[int], bool],
    warn_fn: Callable[..., bool],
    telemetry_note: Callable[..., Any],
) -> int:
    resolved_port, _source = resolve_relay_port_with_source(config)
    relay_port = ensured_port if ensured_port is not None else effective_port_fn(config)
    if is_live or (resolved_port is not None and listening_fn(relay_port)):
        return relay_port

    telemetry_note("credential_relay", "failure", "relay_not_listening")
    if resolved_port is not None:
        log.warning(
            "Credential relay not listening on 127.0.0.1:%d before connecting "
            "to %s -- git auth over the relay will fail (#122)",
            resolved_port, codespace_name,
        )
        warn_fn(resolved_port, codespace_name, context="CodeSpace connect")
    else:
        log.warning(
            "Credential relay not running (no live relay port published by "
            "agent-bridge) before connecting to %s -- git auth over the relay "
            "will fail (#122)",
            codespace_name,
        )
        warn_fn(None, codespace_name, context="CodeSpace connect")
    return relay_port


def prepare_ssh_relay_port(
    config: Any,
    codespace_name: str,
    *,
    no_relay: bool,
    effective_port_fn: Callable[[Any], int],
    listening_fn: Callable[[int], bool],
    warn_fn: Callable[..., bool],
    telemetry_note: Callable[..., Any],
    timeout: float | None = None,
) -> int:
    """Resolve and auto-ensure the host credential relay before CodeSpace SSH."""
    from .relay_launch import LEGACY_RELAY_PORT

    relay_port = effective_port_fn(config)
    if no_relay:
        return relay_port

    resolved_port, _source = resolve_relay_port_with_source(config)
    if listening_fn(relay_port) and (
        resolved_port is not None or relay_port != LEGACY_RELAY_PORT
    ):
        return relay_port

    ensure_timeout = (
        min(float(timeout), _DEFAULT_ENSURE_TIMEOUT)
        if timeout is not None and timeout > 0
        else _DEFAULT_ENSURE_TIMEOUT
    )
    ensured_port, is_live = ensure_bridge_credential_relay(
        config, timeout=ensure_timeout, listening_fn=listening_fn,
    )
    return _finalize_prepared_relay_port(
        config, codespace_name, ensured_port, is_live,
        effective_port_fn=effective_port_fn,
        listening_fn=listening_fn,
        warn_fn=warn_fn,
        telemetry_note=telemetry_note,
    )


async def prepare_ssh_relay_port_async(
    config: Any,
    codespace_name: str,
    *,
    no_relay: bool,
    effective_port_fn: Callable[[Any], int],
    listening_fn: Callable[[int], bool],
    warn_fn: Callable[..., bool],
    telemetry_note: Callable[..., Any],
    timeout: float | None = None,
) -> int:
    """Async cancellable relay ensure bounded by the caller's overall timeout."""
    from .relay_launch import LEGACY_RELAY_PORT

    relay_port = effective_port_fn(config)
    if no_relay:
        return relay_port

    resolved_port, _source = resolve_relay_port_with_source(config)
    if listening_fn(relay_port) and (
        resolved_port is not None or relay_port != LEGACY_RELAY_PORT
    ):
        return relay_port

    ensured_port, is_live = await ensure_bridge_credential_relay_async(
        config, timeout=timeout, listening_fn=listening_fn,
    )
    return _finalize_prepared_relay_port(
        config, codespace_name, ensured_port, is_live,
        effective_port_fn=effective_port_fn,
        listening_fn=listening_fn,
        warn_fn=warn_fn,
        telemetry_note=telemetry_note,
    )
