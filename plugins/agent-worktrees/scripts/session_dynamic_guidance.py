"""Consolidated, fault-isolated dynamic session-guidance runner with TTL cache.

Invoked once per session from ``agent-worktrees`` ``sessionStart`` so dynamic
session-guidance plugins (``agent-dispatch``, ``agent-index``,
``ai-attribution``)
do not spawn separate per-plugin PowerShell/bash +
``hook-uv-python`` launcher chains on every session launch (#15386).

In one bounded pass from the already-running Python interpreter, this module:
1. Discovers active sibling dynamic-guidance plugins in the marketplace root
   (skipping plugins explicitly disabled in ``settings.json`` and plugins that
   still run their own ``write-session-guidance`` hook in ``hooks.json``).
2. Serves cache-eligible index guidance directly from a bounded
   per-(plugin, version, cwd) disk cache under ``<runtime-root>/dynamic-guidance-cache/``
   with zero subprocesses on warm starts.
3. Executes cache misses and live-state plugins (``agent-dispatch``,
   ``ai-attribution``) concurrently via ``sys.executable -B``
   with ``CREATE_NO_WINDOW`` on Windows and per-plugin timeout + fault isolation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from concurrent.futures import Future, ThreadPoolExecutor, as_completed, wait
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_SESSION_IDENTIFIER = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$")
_MAX_GUIDANCE_BYTES = 16 * 1024
_DEFAULT_OVERALL_DEADLINE_S = 10.0
_CACHE_TTL_OVERRIDE_ENV = "AGENT_WORKTREES_DYNAMIC_GUIDANCE_CACHE_TTL_S"
_FORCE_REFRESH_ENV = "AGENT_WORKTREES_DYNAMIC_GUIDANCE_REFRESH"
_CACHE_SCHEMA_VERSION = 1
_MARKETPLACE_NAME = "copilot-extensions"


@dataclass(frozen=True)
class DynamicPluginSpec:
    name: str
    cacheable: bool
    cache_ttl_s: float
    timeout_s: float


DYNAMIC_PLUGIN_SPECS: tuple[DynamicPluginSpec, ...] = (
    DynamicPluginSpec("agent-dispatch", cacheable=False, cache_ttl_s=0.0, timeout_s=8.0),
    DynamicPluginSpec("agent-index", cacheable=True, cache_ttl_s=120.0, timeout_s=12.0),
    # ai-attribution maintains its own input-invalidated cache and AI_ATTRIBUTION_FORCE_REFRESH.
    DynamicPluginSpec("ai-attribution", cacheable=False, cache_ttl_s=0.0, timeout_s=8.0),
)

DYNAMIC_PLUGIN_NAMES: frozenset[str] = frozenset(spec.name for spec in DYNAMIC_PLUGIN_SPECS)


@dataclass(frozen=True)
class DynamicGuidanceResult:
    session_id: str
    cache_hits: tuple[str, ...]
    executed: tuple[str, ...]
    skipped: tuple[str, ...]
    failed: tuple[str, ...]


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _safe_subdir(parent: Path, name: str) -> Path | None:
    target = parent / name
    try:
        target.mkdir(exist_ok=True)
    except OSError:
        return None
    if _is_link_or_reparse(target):
        return None
    try:
        resolved = target.resolve(strict=True)
        resolved.relative_to(parent.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return resolved


def _resolve_contained_file(root: Path, rel_parts: tuple[str, ...]) -> Path | None:
    current = root
    for part in rel_parts:
        if not part or part in (".", "..") or "/" in part or "\\" in part:
            return None
        current = current / part
        if _is_link_or_reparse(current):
            return None
    try:
        info = current.stat()
        if not stat.S_ISREG(info.st_mode):
            return None
        resolved = current.resolve(strict=True)
        resolved.relative_to(root.resolve(strict=True))
    except (OSError, ValueError):
        return None
    return resolved


def _atomic_write_text(target: Path, content: str) -> bool:
    if target.exists() and _is_link_or_reparse(target):
        return False
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == content:
            return True
    except OSError:
        pass
    tmp_path: Path | None = None
    try:
        fd, raw_tmp = tempfile.mkstemp(
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            text=True,
        )
        tmp_path = Path(raw_tmp)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
        os.replace(tmp_path, target)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _copilot_home(home_dir: Path) -> Path:
    env_home = os.environ.get("COPILOT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    return home_dir / ".copilot"


def _resolve_plugins_root(home_dir: Path, explicit_root: Path | None) -> Path | None:
    if explicit_root is not None:
        return (
            explicit_root
            if explicit_root.is_dir() and not _is_link_or_reparse(explicit_root)
            else None
        )
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        plugin_dir = here.parents[1]
        parent_root = here.parents[2]
        if (
            plugin_dir.name == "agent-worktrees"
            and parent_root.name != "_direct"
            and (plugin_dir / "plugin.json").is_file()
            and not _is_link_or_reparse(parent_root)
        ):
            return parent_root
    installed = _copilot_home(home_dir) / "installed-plugins" / _MARKETPLACE_NAME
    if installed.is_dir() and not _is_link_or_reparse(installed):
        return installed
    return None


_REPO_SETTINGS_RELS: tuple[tuple[str, ...], ...] = (
    (".claude", "settings.json"),
    (".claude", "settings.local.json"),
    (".github", "copilot", "settings.json"),
    (".github", "copilot", "settings.local.json"),
)


def _strip_leading_json_comments(text: str) -> str:
    lines = text.splitlines(keepends=True)
    idx = 0
    while idx < len(lines) and (not lines[idx].strip() or lines[idx].lstrip().startswith("//")):
        idx += 1
    return "".join(lines[idx:])


def _is_repo_trusted(copilot_home: Path, cwd: Path) -> bool:
    config_path = copilot_home / "config.json"
    if not config_path.is_file() or _is_link_or_reparse(config_path):
        return False
    try:
        raw = json.loads(_strip_leading_json_comments(config_path.read_text(encoding="utf-8-sig")))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(raw, dict):
        return False
    folders: list[str] = []
    for key in ("trustedFolders", "trusted_folders"):
        value = raw.get(key)
        if isinstance(value, list):
            folders.extend(item for item in value if isinstance(item, str) and item.strip())
    if not folders:
        return False
    try:
        resolved_cwd = cwd.expanduser().resolve(strict=True)
    except OSError:
        return False
    for entry in folders:
        try:
            trusted = Path(entry).expanduser().resolve(strict=True)
            resolved_cwd.relative_to(trusted)
            return True
        except (OSError, ValueError):
            continue
    return False


def _activation_states(
    home_dir: Path,
    marketplace: str,
    *,
    cwd: Path | None = None,
) -> dict[str, bool]:
    copilot_home = _copilot_home(home_dir)
    settings_paths: list[Path] = [
        copilot_home / "settings.json",
        copilot_home / "settings.local.json",
    ]
    if (
        cwd is not None
        and cwd.is_dir()
        and not _is_link_or_reparse(cwd)
        and _is_repo_trusted(copilot_home, cwd)
    ):
        for rel_parts in _REPO_SETTINGS_RELS:
            settings_paths.append(cwd.joinpath(*rel_parts))
    states: dict[str, bool] = {}
    for settings_path in settings_paths:
        if not settings_path.is_file() or _is_link_or_reparse(settings_path):
            continue
        try:
            raw = json.loads(
                _strip_leading_json_comments(settings_path.read_text(encoding="utf-8-sig"))
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw, dict):
            continue
        enabled_map = raw.get("enabledPlugins")
        if isinstance(enabled_map, dict):
            for key, value in enabled_map.items():
                if not isinstance(key, str) or not isinstance(value, bool):
                    continue
                if "@" not in key:
                    continue
                pname, mkt = key.split("@", 1)
                if mkt == marketplace or mkt == _MARKETPLACE_NAME:
                    states[pname] = value
    return states


def _has_own_guidance_hook(plugin_dir: Path) -> bool:
    hooks_path = _resolve_contained_file(plugin_dir, ("hooks.json",))
    if hooks_path is None:
        return False
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return False
    if not isinstance(data, dict):
        return False
    hooks_obj = data.get("hooks")
    if not isinstance(hooks_obj, dict):
        return False
    session_start = hooks_obj.get("sessionStart")
    if not isinstance(session_start, list):
        return False
    return "write-session-guidance" in json.dumps(session_start)


def _plugin_version(plugin_dir: Path) -> str:
    manifest = _resolve_contained_file(plugin_dir, ("plugin.json",))
    if manifest is None:
        return ""
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if isinstance(raw, dict):
        ver = raw.get("version")
        if isinstance(ver, str):
            return ver.strip()
    return ""


def _is_force_refresh() -> bool:
    return os.environ.get(_FORCE_REFRESH_ENV, "").strip().lower() in ("1", "true", "yes")


def _effective_ttl(spec: DynamicPluginSpec) -> float:
    if not spec.cacheable:
        return 0.0
    override = os.environ.get(_CACHE_TTL_OVERRIDE_ENV, "").strip()
    if override:
        try:
            return max(0.0, float(override))
        except ValueError:
            pass
    return max(0.0, spec.cache_ttl_s)


def _is_cacheable_guidance(content: str) -> bool:
    """Reject deadline-degraded or unavailable placeholder guidance from the TTL cache."""
    lowered = content.lower()
    for marker in (
        "unavailable for this session",
        "was omitted because",
        "command catalog unavailable",
        "guidance degraded",
    ):
        if marker in lowered:
            return False
    return True


def _cache_dir(home_dir: Path) -> Path | None:
    wt_home = os.environ.get("AGENT_WORKTREES_HOME", "").strip()
    if wt_home:
        base = Path(wt_home).expanduser()
        try:
            base.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        if _is_link_or_reparse(base):
            return None
        return _safe_subdir(base, "dynamic-guidance-cache")
    base_parent = _safe_subdir(home_dir, ".agent-worktrees")
    if base_parent is None:
        return None
    return _safe_subdir(base_parent, "dynamic-guidance-cache")


def _path_first_mode(home_dir: Path) -> tuple[bool, Callable[[str], str]]:
    pf_path = Path(__file__).resolve().with_name("path_first_guidance.py")
    if pf_path.is_file():
        try:
            ns: dict[str, Any] = {"__file__": str(pf_path)}
            exec(compile(pf_path.read_text(encoding="utf-8"), str(pf_path), "exec"), ns)
            enabled_fn = ns.get("path_first_enabled")
            rewrite_fn = ns.get("rewrite_anti_path_prose")
            if callable(enabled_fn) and callable(rewrite_fn):
                return bool(enabled_fn(home=home_dir)), rewrite_fn
        except Exception:
            pass
    return True, lambda text: text


def _cache_key(plugin_name: str, plugin_dir: Path, cwd: str, *, path_first: bool = True) -> str:
    parts = [
        str(_CACHE_SCHEMA_VERSION),
        "pf1" if path_first else "pf0",
        plugin_name,
        _plugin_version(plugin_dir),
        str(plugin_dir.resolve()),
        cwd,
        os.environ.get("COPILOT_EXTENSIONS_CONTEXT", ""),
        os.environ.get("COPILOT_HOME", ""),
    ]
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{plugin_name}-{digest}.json"


def _read_cache(cache_file: Path, ttl_s: float, *, now: float) -> str | None:
    if ttl_s <= 0.0 or not cache_file.is_file() or _is_link_or_reparse(cache_file):
        return None
    try:
        raw = json.loads(cache_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    if raw.get("schema_version") != _CACHE_SCHEMA_VERSION:
        return None
    stored_at = raw.get("stored_at")
    content = raw.get("content")
    if not isinstance(stored_at, (int, float)) or not isinstance(content, str):
        return None
    if (now - float(stored_at)) >= ttl_s:
        return None
    if not content or len(content.encode("utf-8")) > _MAX_GUIDANCE_BYTES:
        return None
    return content


def _write_cache(cache_file: Path, content: str, *, now: float) -> None:
    if not content or len(content.encode("utf-8")) > _MAX_GUIDANCE_BYTES:
        return
    payload = json.dumps(
        {
            "schema_version": _CACHE_SCHEMA_VERSION,
            "stored_at": now,
            "content": content,
        },
        separators=(",", ":"),
    )
    _atomic_write_text(cache_file, payload)


def _safe_copilot_dir(home_dir: Path) -> Path | None:
    override = os.environ.get("COPILOT_HOME", "").strip()
    if override and home_dir == Path.home():
        if not os.path.isabs(override):
            return None
        copilot_root = Path(override)
        cursor = copilot_root
        while True:
            if cursor.exists() and _is_link_or_reparse(cursor):
                return None
            if cursor.parent == cursor:
                break
            cursor = cursor.parent
        try:
            copilot_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
        if _is_link_or_reparse(copilot_root):
            return None
        try:
            return copilot_root.resolve(strict=True)
        except OSError:
            return None
    return _safe_subdir(home_dir, ".copilot")


def _session_instructions_dir(home_dir: Path, session_id: str) -> Path | None:
    copilot_dir = _safe_copilot_dir(home_dir)
    if copilot_dir is None:
        return None
    state_root = _safe_subdir(copilot_dir, "session-state")
    if state_root is None:
        return None
    session_dir = _safe_subdir(state_root, session_id)
    if session_dir is None:
        return None
    return _safe_subdir(session_dir, "instructions")


def _terminate_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Terminate a live, owned writer process/group and settle cleanup safely.

    Refuses PID-based teardown once the root process has exited (to avoid PID
    reuse races) or when the process identity is invalid/mismatched.
    """
    if proc.poll() is not None:
        return
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return
    try:
        if os.name == "posix":
            # Writers are spawned with start_new_session=True, so an owned group
            # always satisfies pgid == pid; never killpg a foreign/parent group.
            pgid = getattr(os, "getpgid")(pid)
            if pgid == pid and proc.poll() is None:
                getattr(os, "killpg")(pgid, getattr(signal, "SIGKILL"))
            elif proc.poll() is None:
                proc.kill()
        else:
            taskkill = shutil.which("taskkill")
            if taskkill and proc.poll() is None:
                subprocess.run(
                    [taskkill, "/T", "/F", "/PID", str(pid)],
                    capture_output=True,
                    timeout=3.0,
                    check=False,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            elif proc.poll() is None:
                proc.kill()
    except (OSError, subprocess.SubprocessError):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=1.0)
    except (OSError, subprocess.SubprocessError):
        pass


def _retain_writer_until_exit(proc: subprocess.Popen[bytes]) -> None:
    # A timeout/failure from the first wait did not transfer custody. Keep the
    # original Popen owner alive; the outer hook wait is separately bounded.
    while True:
        try:
            if proc.poll() is not None:
                return
            proc.wait(timeout=0.25)
        except subprocess.TimeoutExpired:
            pass
        except (OSError, subprocess.SubprocessError):
            time.sleep(0.25)


def _run_dynamic_writer(
    spec: DynamicPluginSpec,
    plugin_dir: Path,
    writer_script: Path,
    staged_payload: bytes,
    staged_output: Path,
    *,
    home_dir: Path,
    mono_deadline: float,
    wall_deadline: float,
    retain_unconfirmed_exit: bool = False,
) -> str | None:
    """Execute a sibling writer into launch-private staging under an absolute deadline.

    Returns the validated UTF-8 content written to ``staged_output``, or ``None``
    on expiration, error, or silent no-output exit.
    """
    remaining = min(spec.timeout_s, mono_deadline - time.monotonic())
    if remaining <= 0.5:
        return None
    python_path = Path(sys.executable)
    if os.name == "nt" and python_path.name.casefold() == "pythonw.exe":
        candidate = python_path.with_name("python.exe")
        if candidate.is_file():
            python_path = candidate
    env = dict(os.environ)
    env["COPILOT_PLUGIN_ROOT"] = str(plugin_dir)
    env["PLUGIN_ROOT"] = str(plugin_dir)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(home_dir)
    env["COPILOT_HOME"] = str(staged_output.parents[4])
    # Sibling writers can compare COPILOT_EXTENSIONS_GUIDANCE_DEADLINE
    # against time.perf_counter() and reserve their own cleanup margin before this
    # exact outer cutoff so separate-session contributors are reaped cleanly.
    env["COPILOT_EXTENSIONS_GUIDANCE_DEADLINE"] = (
        f"{time.perf_counter() + remaining:.3f}"
    )
    if os.name == "nt":
        env["USERPROFILE"] = str(home_dir)
    env.pop("PYTHONPATH", None)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": env,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        popen_kwargs["start_new_session"] = True

    proc: subprocess.Popen[bytes] | None = None
    try:
        proc = subprocess.Popen(
            [str(python_path), "-B", str(writer_script)],
            **popen_kwargs,
        )
        proc.communicate(input=staged_payload, timeout=max(0.5, remaining))
    except subprocess.TimeoutExpired:
        if proc is not None:
            _terminate_process_tree(proc)
        return None
    except OSError:
        if proc is not None:
            _terminate_process_tree(proc)
        return None
    finally:
        if proc is not None and retain_unconfirmed_exit:
            _retain_writer_until_exit(proc)

    if proc.returncode != 0:
        return None
    if not staged_output.is_file() or _is_link_or_reparse(staged_output):
        return None
    try:
        content = staged_output.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    if not content.strip() or len(content.encode("utf-8")) > _MAX_GUIDANCE_BYTES:
        return None
    return content


def _make_stage_session_id(session_id: str) -> str:
    suffix = f".stg-{secrets.token_hex(4)}"
    max_prefix = 128 - len(suffix)
    return session_id[:max_prefix] + suffix


def materialize_dynamic_session_guidance(
    payload: Mapping[str, object],
    *,
    home: Path | None = None,
    plugins_root: Path | None = None,
    specs: tuple[DynamicPluginSpec, ...] = DYNAMIC_PLUGIN_SPECS,
    overall_deadline_s: float = _DEFAULT_OVERALL_DEADLINE_S,
    is_current_owner: Callable[[], bool] | None = None,
    mutation_lock: Callable[[], AbstractContextManager[object]] | None = None,
) -> DynamicGuidanceResult | None:
    """Run or serve cached dynamic session-guidance writers in one bounded pass."""
    raw_session_id = payload.get("sessionId")
    if not isinstance(raw_session_id, str) or not _SESSION_IDENTIFIER.fullmatch(raw_session_id):
        return None
    # Never forward agent-worktrees' explicit cell receipt to sibling plugins or
    # silently discard explicit-context isolation.
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        return DynamicGuidanceResult(
            session_id=raw_session_id,
            cache_hits=(),
            executed=(),
            skipped=tuple(sorted(spec.name for spec in specs)),
            failed=(),
        )
    owner_ok = is_current_owner or (lambda: True)
    lock_factory = mutation_lock or (lambda: nullcontext())
    with lock_factory():
        if not owner_ok():
            return None
    session_id = raw_session_id
    home_dir = home or Path.home()
    root = _resolve_plugins_root(home_dir, plugins_root)
    if root is None:
        return None
    instructions_dir = _session_instructions_dir(home_dir, session_id)
    if instructions_dir is None:
        return None

    cwd = payload.get("cwd")
    cwd_str = cwd.strip() if isinstance(cwd, str) else ""
    cwd_path = Path(cwd_str) if cwd_str else None
    marketplace = root.name if root.name != "plugins" else _MARKETPLACE_NAME
    states = _activation_states(home_dir, marketplace, cwd=cwd_path)
    cache_root = _cache_dir(home_dir)
    path_first_active, rewrite_prose = _path_first_mode(home_dir)
    now = time.time()
    bounded_budget = max(1.0, overall_deadline_s)
    mono_deadline = time.monotonic() + bounded_budget
    wall_deadline = now + bounded_budget

    cache_hits: list[str] = []
    skipped: list[str] = []
    executed: list[str] = []
    failed: list[str] = []
    to_execute: list[tuple[DynamicPluginSpec, Path, Path, Path | None]] = []

    for spec in specs:
        if not owner_ok():
            return None
        try:
            plugin_dir = root / spec.name
            if (
                states.get(spec.name) is not True
                or not plugin_dir.is_dir()
                or _is_link_or_reparse(plugin_dir)
                or _has_own_guidance_hook(plugin_dir)
            ):
                skipped.append(spec.name)
                continue
            writer_script = _resolve_contained_file(
                plugin_dir, ("scripts", "write_session_guidance.py")
            )
            if writer_script is None:
                skipped.append(spec.name)
                continue
            ttl_s = _effective_ttl(spec)
            force_refresh = _is_force_refresh()
            cache_file = (
                (
                    cache_root
                    / _cache_key(
                        spec.name, plugin_dir, cwd_str, path_first=path_first_active
                    )
                )
                if (cache_root is not None and ttl_s > 0.0)
                else None
            )
            if cache_file is not None and not force_refresh:
                cached = _read_cache(cache_file, ttl_s, now=now)
                if cached is not None:
                    with lock_factory():
                        if not owner_ok():
                            return None
                        plugin_instr_dir = _safe_subdir(instructions_dir, spec.name)
                        if plugin_instr_dir is not None and _atomic_write_text(
                            plugin_instr_dir / "session-guidance.instructions.md", cached
                        ):
                            cache_hits.append(spec.name)
                            continue
            to_execute.append((spec, plugin_dir, writer_script, cache_file))
        except Exception:
            failed.append(spec.name)
            continue

    if to_execute and owner_ok():
        stage_sid = _make_stage_session_id(session_id)
        stage_instructions = _session_instructions_dir(home_dir, stage_sid)
        if stage_instructions is not None:
            stage_session_dir = stage_instructions.parent
            staged_payload_dict = dict(payload)
            staged_payload_dict["sessionId"] = stage_sid
            encoded_stage = json.dumps(staged_payload_dict, separators=(",", ":")).encode("utf-8")
            workers = min(4, len(to_execute))
            pool = ThreadPoolExecutor(max_workers=workers)
            futures: dict[Future[str | None], tuple[DynamicPluginSpec, Path | None]] = {}
            settled: set[str] = set()
            handler = signal.getsignal(signal.SIGTERM)
            register = getattr(handler, "register_writer_settlement", None)
            submit_guard = getattr(handler, "standalone_writer_guard", nullcontext)

            def settle_writers() -> bool:
                # The running futures own their child timeouts and reap. Queued
                # futures were already cancelled by the pool's shutdown.
                active = [future for future in futures if not future.done()]
                _, pending = wait(
                    active, timeout=max(0.0, mono_deadline + 1.5 - time.monotonic()),
                )
                if not pending:
                    clean_stage()
                return not pending

            def clean_stage() -> None:
                try:
                    if not _is_link_or_reparse(stage_session_dir):
                        shutil.rmtree(stage_session_dir, ignore_errors=True)
                except OSError:
                    pass

            if register is not None:
                register(settle_writers)
            try:
                for spec, plugin_dir, writer_script, cache_file in to_execute:
                    if not owner_ok() or time.monotonic() >= mono_deadline:
                        break
                    staged_output = (
                        stage_instructions / spec.name / "session-guidance.instructions.md"
                    )
                    with submit_guard():
                        fut = pool.submit(
                            _run_dynamic_writer,
                            spec,
                            plugin_dir,
                            writer_script,
                            encoded_stage,
                            staged_output,
                            home_dir=home_dir,
                            mono_deadline=mono_deadline,
                            wall_deadline=wall_deadline,
                            retain_unconfirmed_exit=register is not None,
                        )
                        futures[fut] = (spec, cache_file)

                try:
                    wait_budget = max(0.1, mono_deadline - time.monotonic())
                    for fut in as_completed(futures, timeout=wait_budget):
                        spec, cache_file = futures[fut]
                        settled.add(spec.name)
                        staged_content: str | None = None
                        try:
                            staged_content = fut.result()
                            if staged_content is not None and path_first_active:
                                staged_content = rewrite_prose(staged_content)
                        except Exception:
                            staged_content = None
                        with lock_factory():
                            if not owner_ok():
                                return None
                            plugin_instr_dir = _safe_subdir(instructions_dir, spec.name)
                            target_file = (
                                (plugin_instr_dir / "session-guidance.instructions.md")
                                if plugin_instr_dir is not None
                                else None
                            )
                            if staged_content is not None and target_file is not None:
                                if _atomic_write_text(target_file, staged_content):
                                    executed.append(spec.name)
                                    if cache_file is not None and _is_cacheable_guidance(staged_content):
                                        _write_cache(cache_file, staged_content, now=time.time())
                                else:
                                    failed.append(spec.name)
                            else:
                                failed.append(spec.name)
                                if (
                                    target_file is not None
                                    and target_file.is_file()
                                    and not _is_link_or_reparse(target_file)
                                ):
                                    try:
                                        target_file.unlink(missing_ok=True)
                                    except OSError:
                                        pass
                except FuturesTimeoutError:
                    for fut, (spec, _cache_file) in futures.items():
                        if spec.name not in settled:
                            fut.cancel()
                            failed.append(spec.name)
                            with lock_factory():
                                if owner_ok():
                                    stale = (
                                        instructions_dir
                                        / spec.name
                                        / "session-guidance.instructions.md"
                                    )
                                    if stale.is_file() and not _is_link_or_reparse(stale):
                                        try:
                                            stale.unlink(missing_ok=True)
                                        except OSError:
                                            pass
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
                if register is None:
                    clean_stage()

    return DynamicGuidanceResult(
        session_id=session_id,
        cache_hits=tuple(sorted(cache_hits)),
        executed=tuple(sorted(executed)),
        skipped=tuple(sorted(skipped)),
        failed=tuple(sorted(failed)),
    )


def materialize_for_launch(
    runtime: Any,
    target: Path,
    payload: Mapping[str, object],
    *,
    home: Path | None = None,
    overall_deadline_s: float = _DEFAULT_OVERALL_DEADLINE_S,
) -> DynamicGuidanceResult | None:
    """Run dynamic guidance consolidation guarded by ``hook_runtime`` launch ownership."""
    incoming_owner = runtime._guidance_owner(runtime.guidance_marker(dict(payload)))
    if incoming_owner is None:
        return None

    def _still_owner() -> bool:
        existing = runtime.read_bounded_text(target, limit=16 * 1024)
        return existing is not None and bool(
            runtime._guidance_owner(existing) == incoming_owner
        )

    return materialize_dynamic_session_guidance(
        payload,
        home=home,
        overall_deadline_s=overall_deadline_s,
        is_current_owner=_still_owner,
        mutation_lock=lambda: runtime._guidance_lock(target),
    )


def fit_guidance_budget(
    *,
    header: str,
    contexts: list[str],
    floor: str,
    machine: str,
    marker: str,
    max_bytes: int = _MAX_GUIDANCE_BYTES,
) -> str:
    """Trim trailing prose to fit ``max_bytes`` while preserving catalog, machine, and marker."""
    truncation_notice = "\n... (session guidance truncated to fit 16 KiB budget)"
    suffix = "\n\n" + machine + "\n" + marker
    overhead = len((header + suffix).encode("utf-8"))
    kept = list(contexts)
    while len(kept) > 1:
        kept.pop()
        candidate = header + "\n\n".join(kept) + suffix
        if len(candidate.encode("utf-8")) <= max_bytes:
            return candidate
    if kept:
        notice_bytes = len(truncation_notice.encode("utf-8"))
        available = max_bytes - overhead - notice_bytes
        if available > 0:
            trimmed = (
                kept[0].encode("utf-8")[:available].decode("utf-8", errors="ignore").rstrip()
            )
            candidate = header + trimmed + truncation_notice + suffix
            if len(candidate.encode("utf-8")) <= max_bytes:
                return candidate
    return (
        header
        + "Current agent-worktrees session guidance was omitted because "
        "it exceeded the bounded file budget. Treat guidance as "
        "unavailable for this session-start invocation.\n\n"
        + (floor + "\n\n" if floor else "")
        + machine + "\n" + marker
    )


