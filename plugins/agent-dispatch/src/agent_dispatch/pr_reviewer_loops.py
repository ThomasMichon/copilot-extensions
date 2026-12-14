"""Registrar core for ``agent-pull-requests``-backed charter reviewer loops.

Lets any repository declare a charter-backed PR reviewer subscribed to a
webhook-powered ``agent-pull-requests`` master service via
``extends: global:pr-reviewer`` + a compact ``pr_service:`` block, without
hand-authoring emitter, retained-relevance, side-load, or lifecycle-evaluator
command wiring.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import threading
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_procutil import no_window_kwargs

from .registrar import RegistrarError
from .repository_resources import resolve_execution_resources

PR_SERVICE_CAPABILITIES_SCHEMA = "agent-pull-requests.master-cli-capabilities"
BASE_PR_SERVICE_CAPABILITIES = frozenset(
    {
        "emit-reviewer/v1",
        "emit-reviewer-check-retained/v1",
        "evaluate-reviewer/v1",
    }
)
STEER_RETAINED_CAPABILITY = "emit-reviewer-steer-retained/v1"

_PR_SERVICE_KEYS = frozenset(
    {
        "target",
        "reviewer",
        "provider",
        "endpoint",
        "expected_repo",
        "account",
        "namespace",
        "master_config",
        "max_age_seconds",
        "interval_seconds",
        "timeout_seconds",
        "relevance_batch_size",
        "steer_retained",
        "steer_state_file",
        "apr_command",
        "dispatch_command",
    }
)


def _req_str(mapping: Mapping[str, Any], key: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a non-empty string")
    return value.strip()


def _opt_str(mapping: Mapping[str, Any], key: str) -> str | None:
    if key not in mapping or mapping[key] is None:
        return None
    return _req_str(mapping, key)


def _opt_int(
    mapping: Mapping[str, Any], key: str, *, default: int, minimum: int, maximum: int,
) -> int:
    if key not in mapping or mapping[key] is None:
        return default
    value = mapping[key]
    if type(value) is not int or not minimum <= value <= maximum:
        raise RegistrarError(
            f"reviewer-loop pr_service.{key}: expected integer in {minimum}..{maximum}"
        )
    return value


def _opt_timeout(mapping: Mapping[str, Any], key: str, *, default: float) -> float:
    if key not in mapping or mapping[key] is None:
        return default
    value = mapping[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a positive number")
    result = float(value)
    if not math.isfinite(result) or not 1.0 <= result <= 300.0:
        raise RegistrarError(f"reviewer-loop pr_service.{key}: expected a number in 1..300")
    return result


def _validate_https_endpoint(endpoint: str) -> str:
    parsed = urlsplit(endpoint)
    if (
        endpoint.endswith("/")
        or parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise RegistrarError(
            "reviewer-loop pr_service.endpoint: expected a clean https:// base URL without trailing slash"
        )
    return endpoint


def _common_scope_args(pr_service: Mapping[str, Any]) -> list[str]:
    args: list[str] = [
        "--target",
        _req_str(pr_service, "target"),
        "--reviewer",
        _req_str(pr_service, "reviewer"),
    ]
    max_age = _opt_int(
        pr_service, "max_age_seconds", default=1800, minimum=1, maximum=86400,
    )
    args.extend(["--max-age-seconds", str(max_age)])

    provider = _opt_str(pr_service, "provider")
    if provider is not None:
        if provider not in {"github", "gitea"}:
            raise RegistrarError(
                "reviewer-loop pr_service.provider: expected 'github' or 'gitea'"
            )
        args.extend(["--provider", provider])

    endpoint = _opt_str(pr_service, "endpoint")
    if endpoint is not None:
        args.extend(["--endpoint", _validate_https_endpoint(endpoint)])

    for key, flag in (
        ("expected_repo", "--repo"),
        ("account", "--account"),
        ("namespace", "--namespace"),
        ("master_config", "--master-config"),
    ):
        val = _opt_str(pr_service, key)
        if val is not None:
            args.extend([flag, val])
    return args


def synthesize_pr_service_reviewer_loop(data: Mapping[str, Any]) -> dict[str, Any]:
    """Expand a ``pr_service:`` block into standard ``reviewer-loop`` emitter/evaluator/pool."""
    raw_pr = data.get("pr_service")
    if not isinstance(raw_pr, Mapping):
        raise RegistrarError(
            f"reviewer-loop pr_service: expected a mapping, got {type(raw_pr).__name__}"
        )
    unknown = sorted(set(raw_pr) - _PR_SERVICE_KEYS)
    if unknown:
        raise RegistrarError(
            f"reviewer-loop pr_service: unknown key(s) {unknown}; known: {sorted(_PR_SERVICE_KEYS)}"
        )

    name = _req_str(data, "name")
    repo = _req_str(data, "repo")
    task_label = _req_str(data, "task_label")

    apr_cmd = _opt_str(raw_pr, "apr_command") or "agent-pull-requests"
    interval_seconds = _opt_int(
        raw_pr, "interval_seconds", default=30, minimum=5, maximum=86400,
    )
    timeout_seconds = _opt_timeout(raw_pr, "timeout_seconds", default=30.0)
    relevance_batch = _opt_int(
        raw_pr, "relevance_batch_size", default=25, minimum=1, maximum=100,
    )
    steer_retained = raw_pr.get("steer_retained", True)
    if not isinstance(steer_retained, bool):
        raise RegistrarError("reviewer-loop pr_service.steer_retained: expected true/false")
    dispatch_cmd = _opt_str(raw_pr, "dispatch_command")
    steer_state_file = _opt_str(raw_pr, "steer_state_file")

    scope_args = _common_scope_args(raw_pr)

    emit_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        *scope_args,
        "--task-label",
        task_label,
        "--dispatch-repo",
        repo,
    ]
    if steer_retained:
        if dispatch_cmd is not None:
            emit_command.extend(["--dispatch-command", dispatch_cmd])
        else:
            emit_command.append("--steer-retained")
        if steer_state_file is not None:
            emit_command.extend(["--steer-state-file", steer_state_file])

    relevance_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        "--check-retained",
        *scope_args,
    ]
    side_load_command: list[str] = [
        apr_cmd,
        "master",
        "emit-reviewer",
        *scope_args,
        "--task-label",
        task_label,
        "--dispatch-repo",
        repo,
        "--change-ref",
        "{change_ref}",
    ]
    if steer_retained:
        if dispatch_cmd is not None:
            side_load_command.extend(["--dispatch-command", dispatch_cmd])
        else:
            side_load_command.append("--steer-retained")
        if steer_state_file is not None:
            side_load_command.extend(["--steer-state-file", steer_state_file])

    eval_command: list[str] = [
        apr_cmd,
        "master",
        "evaluate-reviewer",
        *scope_args,
    ]

    raw_emitter = data.get("emitter")
    emitter: dict[str, Any] = dict(raw_emitter) if isinstance(raw_emitter, Mapping) else {}
    if raw_emitter is not None and not isinstance(raw_emitter, Mapping):
        raise RegistrarError("reviewer-loop emitter: expected a mapping")
    if "command" in emitter:
        raise RegistrarError(
            "reviewer-loop pr_service: cannot combine pr_service with a manual emitter.command"
        )
    emitter = {
        "command": emit_command,
        "interval_seconds": interval_seconds,
        "timeout_seconds": timeout_seconds,
        "task_output": "json",
        "source": "pr-service",
        "require_verification": True,
        "relevance": {
            "command": relevance_command,
            "batch_size": relevance_batch,
            "timeout_seconds": timeout_seconds,
        },
        "side_load": {
            "command": side_load_command,
        },
        **emitter,
    }

    raw_evaluator = data.get("evaluator")
    evaluator: dict[str, Any] = dict(raw_evaluator) if isinstance(raw_evaluator, Mapping) else {}
    if raw_evaluator is not None and not isinstance(raw_evaluator, Mapping):
        raise RegistrarError("reviewer-loop evaluator: expected a mapping")
    evaluator_ref = (
        str(evaluator["evaluator_ref"]).strip()
        if isinstance(evaluator.get("evaluator_ref"), str) and evaluator["evaluator_ref"].strip()
        else f"{name}-lifecycle"
    )
    if "evaluator_spec" not in evaluator:
        eval_spec: dict[str, Any] = {
            "scripts": {evaluator_ref: eval_command},
            "timeout_seconds": timeout_seconds,
        }
        if isinstance(emitter.get("cwd"), str) and emitter["cwd"]:
            eval_spec["cwd"] = emitter["cwd"]
        if isinstance(emitter.get("env"), Mapping) and emitter["env"]:
            eval_spec["env"] = dict(emitter["env"])
        evaluator = {
            "name": evaluator.get("name") or f"{name}-verification",
            "evaluator_ref": evaluator_ref,
            "evaluator_spec": eval_spec,
            "timeout_seconds": timeout_seconds,
            **evaluator,
        }

    raw_pool = data.get("pool")
    if not isinstance(raw_pool, Mapping):
        raise RegistrarError("reviewer-loop pool: expected a mapping")
    pool = dict(raw_pool)
    raw_body = pool.get("body")
    body: dict[str, Any] = dict(raw_body) if isinstance(raw_body, Mapping) else {}
    if raw_body is not None and not isinstance(raw_body, Mapping):
        raise RegistrarError("reviewer-loop pool.body: expected a mapping")
    body.setdefault("type", "headless")
    for label_key in (
        "disposable_cli_labels",
        "idle_nudge_exempt_labels",
        "steering_disallowed_labels",
    ):
        body.setdefault(label_key, [task_label])
    pool["body"] = body

    expanded = dict(data)
    expanded.pop("pr_service", None)
    expanded["emitter"] = emitter
    expanded["evaluator"] = evaluator
    expanded["pool"] = pool
    return expanded


_PROBE_CACHE_LOCK = threading.Lock()
_Fingerprint = tuple[str, int, int, str, str, str, int, str, int, int]
_PROBE_CACHE: dict[_Fingerprint, frozenset[str]] = {}
_MAX_PROBE_CACHE = 32


def clear_pr_service_runtime_probe_cache() -> None:
    """Clear cached runtime capability probes (for tests or explicit resets)."""
    with _PROBE_CACHE_LOCK:
        _PROBE_CACHE.clear()


def _detect_runtime_root(launcher: Path, env: Mapping[str, str]) -> Path | None:
    """Resolve the agent-pull-requests runtime root backing a binstub launcher."""
    try:
        head = launcher.read_bytes()[:4096]
    except OSError:
        head = b""
    if head:
        try:
            text = head.decode("utf-8", errors="ignore")
        except Exception:
            text = ""
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("_root="):
                raw_root = stripped[len("_root=") :].strip().strip('"').strip("'")
                if raw_root:
                    return Path(raw_root).expanduser()
    home = env.get("HOME") or env.get("USERPROFILE")
    if home:
        candidate = Path(home) / ".agent-pull-requests"
        if candidate.is_dir():
            return candidate
    return None


def _read_marker(path: Path) -> tuple[str, int]:
    try:
        st = path.stat()
        text = path.read_text(encoding="utf-8", errors="replace").strip()[:256]
        return text, st.st_mtime_ns
    except OSError:
        return "", 0


def _runtime_fingerprint(
    apr_command: str,
    *,
    cwd: str | Path | None,
    env: Mapping[str, str] | None,
) -> _Fingerprint | None:
    """Return an authoritative cache key covering launcher + selected runtime slot.

    Tracks both the launcher binary ``(path, mtime_ns, size)`` and the
    authoritative versioned runtime selection (``current-version``,
    ``payload-dir``, and the selected ``versions/<current-version>`` slot's
    ``mtime_ns``), so upgrades or rollbacks that switch ``current-version``
    without touching the binstub launcher still invalidate cached capabilities.
    """
    eff_env: Mapping[str, str] = env if env is not None else os.environ
    env_path = str(eff_env.get("PATH", ""))
    cwd_str = str(cwd) if cwd is not None else ""
    candidate = Path(apr_command)
    if candidate.is_absolute():
        resolved: Path | None = candidate
    elif "/" in apr_command or "\\" in apr_command:
        base = Path(cwd) if cwd is not None else Path.cwd()
        resolved = base / candidate
    else:
        found = shutil.which(apr_command, path=env_path)
        resolved = Path(found) if found else None
    if resolved is None:
        return None
    try:
        real = resolved.resolve(strict=True)
        st = real.stat()
    except OSError:
        return None

    cur_ver = ""
    cur_ver_mtime = 0
    payload_dir = ""
    payload_dir_mtime = 0
    slot_mtime = 0
    runtime_root = _detect_runtime_root(real, eff_env)
    if runtime_root is not None:
        cur_ver, cur_ver_mtime = _read_marker(runtime_root / "current-version")
        payload_dir, payload_dir_mtime = _read_marker(runtime_root / "payload-dir")
        if cur_ver:
            try:
                slot_mtime = (runtime_root / "versions" / cur_ver).stat().st_mtime_ns
            except OSError:
                slot_mtime = 0

    return (
        str(real),
        st.st_mtime_ns,
        st.st_size,
        cwd_str,
        env_path,
        cur_ver,
        cur_ver_mtime,
        payload_dir,
        payload_dir_mtime,
        slot_mtime,
    )


def _load_persisted_probe(
    cache_path: Path, cache_key: _Fingerprint,
) -> frozenset[str] | None:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("version") != 1
        or raw.get("fingerprint") != list(cache_key)
        or not isinstance(raw.get("capabilities"), list)
        or any(not isinstance(item, str) for item in raw["capabilities"])
    ):
        return None
    return frozenset(raw["capabilities"])


def _save_persisted_probe(
    cache_path: Path, cache_key: _Fingerprint, capabilities: frozenset[str],
) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "version": 1,
                    "fingerprint": list(cache_key),
                    "capabilities": sorted(capabilities),
                },
                sort_keys=True,
                allow_nan=False,
            ),
            encoding="utf-8",
        )
        os.replace(tmp, cache_path)
    except OSError:
        pass


def probe_pr_service_runtime(
    apr_command: str,
    *,
    require_steer_retained: bool = False,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    timeout: float = 10.0,
    use_cache: bool = True,
    cache_path: Path | None = None,
) -> frozenset[str]:
    """Verify the selected executing ``agent-pull-requests`` runtime supports required flags.

    Probes ``<apr_command> master capabilities --json`` in the emitter's exact
    execution context (``cwd`` + ``env``) rather than trusting package-version
    strings or latest payload metadata. Reuses successful probes keyed by the
    authoritative resolved runtime fingerprint (launcher + ``current-version`` +
    ``payload-dir`` + selected version slot), persisted across tick subprocesses
    when ``cache_path`` is provided.
    """
    required = set(BASE_PR_SERVICE_CAPABILITIES)
    if require_steer_retained:
        required.add(STEER_RETAINED_CAPABILITY)

    cache_key = (
        _runtime_fingerprint(apr_command, cwd=cwd, env=env)
        if use_cache and (runner is None or cache_path is not None)
        else None
    )
    if cache_key is not None:
        with _PROBE_CACHE_LOCK:
            cached = _PROBE_CACHE.get(cache_key)
        if cached is None and cache_path is not None:
            cached = _load_persisted_probe(cache_path, cache_key)
            if cached is not None:
                with _PROBE_CACHE_LOCK:
                    if len(_PROBE_CACHE) >= _MAX_PROBE_CACHE:
                        _PROBE_CACHE.clear()
                    _PROBE_CACHE[cache_key] = cached
        if cached is not None:
            missing = sorted(required - cached)
            if missing:
                raise RegistrarError(
                    f"pr_service runtime {apr_command!r} lacks required capabilities {missing}; "
                    "upgrade agent-pull-requests before enabling this reviewer loop "
                    "(provider-first rollout)"
                )
            return cached

    run_fn = subprocess.run if runner is None else runner
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": timeout,
        **no_window_kwargs(),
    }
    if cwd is not None:
        run_kwargs["cwd"] = cwd
    if env is not None:
        run_kwargs["env"] = dict(env)
    try:
        completed = run_fn(
            [apr_command, "master", "capabilities", "--json"],
            **run_kwargs,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RegistrarError(
            f"pr_service runtime {apr_command!r} could not be probed ({exc}); "
            "install or upgrade agent-pull-requests before enabling this reviewer loop "
            "(provider-first rollout)"
        ) from exc
    if completed.returncode != 0:
        raise RegistrarError(
            f"pr_service runtime {apr_command!r} rejected `master capabilities --json` "
            f"(exit {completed.returncode}); upgrade agent-pull-requests to a build "
            f"advertising {sorted(required)} before enabling this reviewer loop "
            "(provider-first rollout)"
        )
    try:
        payload = json.loads(str(completed.stdout or ""))
    except ValueError as exc:
        raise RegistrarError(
            f"pr_service runtime {apr_command!r} returned non-JSON capabilities; "
            "upgrade agent-pull-requests before enabling this reviewer loop"
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema") != PR_SERVICE_CAPABILITIES_SCHEMA
        or type(payload.get("version")) is not int
        or payload.get("version") != 1
        or not isinstance(payload.get("capabilities"), list)
        or any(not isinstance(item, str) for item in payload["capabilities"])
    ):
        raise RegistrarError(
            f"pr_service runtime {apr_command!r} returned an unsupported capability "
            "declaration; upgrade agent-pull-requests before enabling this reviewer loop"
        )
    advertised = frozenset(payload["capabilities"])
    if cache_key is not None:
        with _PROBE_CACHE_LOCK:
            if len(_PROBE_CACHE) >= _MAX_PROBE_CACHE:
                _PROBE_CACHE.clear()
            _PROBE_CACHE[cache_key] = advertised
        if cache_path is not None:
            _save_persisted_probe(cache_path, cache_key, advertised)
    missing = sorted(required - advertised)
    if missing:
        raise RegistrarError(
            f"pr_service runtime {apr_command!r} lacks required capabilities {missing}; "
            "upgrade agent-pull-requests before enabling this reviewer loop "
            "(provider-first rollout)"
        )
    return advertised


def verify_pr_service_emitter_spec(
    spec: Mapping[str, Any],
    *,
    resolved_command: list[str] | None = None,
    resolved_cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    runner: Callable[..., Any] | None = None,
    use_cache: bool = True,
    cache_path: Path | None = None,
) -> frozenset[str] | None:
    """Probe the selected runtime for any ``source: pr-service`` emitter spec.

    Resolves repository resources, ``cwd``, and ``env`` identically to
    ``producers.emitter`` when ``resolved_command`` is not pre-supplied.
    """
    if spec.get("source") != "pr-service":
        return None
    if resolved_command is None:
        raw_cmd = spec.get("command")
        if not isinstance(raw_cmd, (list, tuple)) or not raw_cmd:
            return None
        command, cwd = resolve_execution_resources(
            [str(part) for part in raw_cmd],
            spec.get("cwd"),
            bind_relative_executable=True,
        )
    else:
        command = list(resolved_command)
        cwd = str(resolved_cwd) if resolved_cwd is not None else None
    if (
        len(command) < 3
        or not isinstance(command[0], str)
        or command[1] != "master"
        or command[2] != "emit-reviewer"
    ):
        return None
    merged_env = (
        dict(env)
        if env is not None
        else {**os.environ, **(dict(spec.get("env") or {}))}
    )
    return probe_pr_service_runtime(
        command[0],
        require_steer_retained="--steer-retained" in command,
        cwd=cwd,
        env=merged_env,
        runner=runner,
        use_cache=use_cache,
        cache_path=cache_path,
    )
