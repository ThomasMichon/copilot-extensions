"""Negotiated PR-owner optimization of transactional detached run waiters."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any, cast

import httpx
from agent_procutil.owned_process import OwnedCleanupError
from .delegated_waiter_contract import (
    LEGACY_TRANSITIONS, NATIVE_ONLY_TRANSITIONS, NOTIFICATIONS, PROTOCOL,
    positive_timeout, validate_delegation,
)
from . import procutil

NATIVE_TARGET_MATCH = "native_target_match/v1"
# Targets qualified by negotiate() and consumed by activate() in this process.
_QUALIFIED_TARGETS: dict[str, str] = {}
_NATIVE_PS1_SCRIPT = (
    "$ErrorActionPreference = 'Stop'; "
    "if ($PSVersionTable.PSVersion -lt [version]'7.3') { "
    "[Console]::Error.WriteLine('native PR commands require PowerShell 7.3 or newer'); "
    "exit 126 }; "
    "$PSNativeCommandArgumentPassing = 'Standard'; "
    "[Console]::InputEncoding = New-Object Text.UTF8Encoding($false); "
    "[Console]::OutputEncoding = New-Object Text.UTF8Encoding($false); "
    "$v = [Console]::In.ReadToEnd() | ConvertFrom-Json; "
    "$nativeArguments = @($v.arguments); "
    "& $v.command @nativeArguments; exit $LASTEXITCODE"
)


def requires_native_watch(repo: str, until: list[str] | tuple[str, ...]) -> bool:
    return " " in repo or any(t in NATIVE_ONLY_TRANSITIONS for t in until)


def _has_worktrees_scope_override(args: tuple[str, ...]) -> bool:
    # ``pr-watch wait`` accepts argparse abbreviations; a delegated watch cannot honor these.
    for token in args:
        if token == "--":
            break
        name = token.split("=", 1)[0]
        if name.startswith("-p") or (len(name) >= 3 and any(
            option.startswith(name) for option in ("--host", "--config", "--token", "--project")
        )):
            return True
    return False


def native_worktrees_command(command: tuple[str, ...]) -> str | None:
    if (len(command) < 3 or command[1:3] != ("pr-watch", "wait") or not isinstance(command[0], str)
            or _has_worktrees_scope_override(command[3:])):
        return None
    value = command[0]
    if any(c in value for c in "\0\r\n&|<>^%!"):
        return None
    if os.name == "nt" and PureWindowsPath(value).suffix.lower() in (".cmd", ".bat"):
        return None
    try:
        path = Path(value)
        return str(path) if path.is_absolute() and path.is_file() else None
    except NotImplementedError:
        return os.path.normpath(value) if os.path.isabs(value) and os.path.isfile(value) else None
    except (OSError, ValueError):
        return None


def _snapshot_target_identity(data: object, repo: str, number: int) -> str | None:
    """Return the watch owner's ``target_id`` for a v1 snapshot, or ``None`` if unusable."""
    if not (isinstance(data, dict) and data.get("schema") == "agent-worktrees.pr-snapshot"
            and type(data.get("version")) is int and data["version"] == 1
            and data.get("provider") == "azure-devops"
            and data.get("repo") == repo and type(data.get("pr")) is int and data["pr"] == number
            and (data.get("observation") is not None
                 or data.get("merged") is True or data.get("pr_state") == "closed")):
        return None
    observation = data["observation"] if isinstance(data.get("observation"), dict) else {}
    raw_base = data["api_base"] if "api_base" in data else observation.get("api_base")
    if not isinstance(raw_base, str) or not raw_base.strip():
        return None
    target = ["azure-devops", raw_base.rstrip("/"), repo, number]
    return hashlib.sha256(json.dumps(target).encode()).hexdigest()


def probe_native_ado_target(
    worktrees_cmd: str, repo: str, number: int, *, timeout: float = 30.0,
) -> str | None:
    """Read the caller's snapshot once and return its provider-scoped ``target_id``."""
    if timeout <= 0:
        return None
    try:
        arguments = ["pr-watch", "snapshot", repo, str(number), "--json"]
        if os.name == "nt" and PureWindowsPath(worktrees_cmd).suffix.lower() == ".ps1":
            pwsh = shutil.which("pwsh")
            if not pwsh:
                return None
            encoded = base64.b64encode(_NATIVE_PS1_SCRIPT.encode("utf-16-le")).decode("ascii")
            result = procutil.run_background_capture(
                [pwsh, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                timeout=timeout, env=procutil.agent_worktrees_environment(),
                input_text=json.dumps({"command": worktrees_cmd, "arguments": arguments}),
                encoding="utf-8",
            )
        else:
            result = procutil.run_background_capture(
                [worktrees_cmd, *arguments], timeout=timeout,
                env=procutil.agent_worktrees_environment(),
            )
        if result is None or result.returncode != 0:
            return None
        return _snapshot_target_identity(json.loads(result.stdout), repo, number)
    except OwnedCleanupError as cleanup_error:
        # Fall back only once the retained Job/pipes are settled; otherwise keep custody.
        try:
            cleanup_error.retry_cleanup(deadline=time.monotonic() + 5.0)
        except Exception as retry_exc:
            raise cleanup_error from retry_exc
        return None
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, TypeError):
        return None


def owner_request(prefix: list[str], *args: str, timeout: float = 30.0) -> dict[str, Any]:
    if timeout <= 0:
        raise RuntimeError("watch_owner_unavailable")
    try:
        result = procutil.run_background_capture(
            [*prefix, "watch", *args, "--json"], timeout=timeout,
        )
    except subprocess.SubprocessError:
        raise RuntimeError("ambiguous_watch_response") from None
    if result is None:
        raise RuntimeError("watch_owner_unavailable")
    try:
        value = json.loads(result.stdout)
    except (ValueError, TypeError):
        raise RuntimeError("ambiguous_watch_response") from None
    if not isinstance(value, dict):
        raise RuntimeError("ambiguous_watch_response")
    if result.returncode and not value.get("error"):
        raise RuntimeError("ambiguous_watch_response")
    return cast(dict[str, Any], value)


def credentials_reconstructable(
    args: Any, command: tuple[str, ...], *, intrinsic_environment: dict[str, str] | None = None,
) -> bool:
    # The current PR-owner capability does not attest to its credential
    # environment. Never assume a caller's overrides reached a resident daemon.
    if any(getattr(args, field, None) for field in (
        "token", "control_token", "url", "shared", "local", "message",
        "task_token", "task_token_file", "task_scope_id", "task_url", "task_worker",
    )):
        return False
    if any("token" in part.lower() or "credential" in part.lower() for part in command):
        return False
    if command[1:3] == ("pr-watch", "wait") and _has_worktrees_scope_override(command[3:]):
        return False
    intrinsic_environment = intrinsic_environment or {}
    return not any(
        (key.startswith("AGENT_DISPATCH_") and value != intrinsic_environment.get(key))
        or key in {
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
            "GH_HOST", "GH_CONFIG_DIR", "AZURE_DEVOPS_EXT_PAT",
            "AGENT_PULL_REQUESTS_HOME", "AGENT_WORKTREES_BIND_PROJECT",
        }
        for key, value in os.environ.items()
    )


def negotiate(args: Any, command: tuple[str, ...], client_factory: Callable[..., Any],
              ) -> tuple[dict[str, Any] | None, list[str] | None, str]:
    if not getattr(args, "pr_watch_repo", None):
        return None, None, "not_requested"
    from .delegated_waiter_context import capture
    installation, intrinsic_environment = capture()
    identity: dict[str, Any] = {
        "coordinator_id": "pending", "preparation_id": uuid.uuid4().hex,
        "subscriber_id": "dispatch:" + uuid.uuid4().hex,
        "repo": args.pr_watch_repo, "number": args.pr_watch_number,
        "timeout": positive_timeout(args.pr_watch_timeout),
        "until": list(args.pr_watch_until or ("merged", "closed")), "shared": False,
        **({"installation": installation} if installation is not None else {}),
    }
    validate_delegation(identity)
    if not credentials_reconstructable(args, command, intrinsic_environment=intrinsic_environment):
        return None, None, "caller_context_requires_process"
    try:
        callback_prefix(installation)
    except (OSError, ValueError):
        return None, None, "callback_entry_unavailable"
    prefix = procutil.agent_pull_requests_launch_prefix()
    if prefix is None:
        return None, None, "optional_owner_absent"
    try:
        with client_factory(args) as client:
            capability = client.health().get("delegated_run_waiters", {})
        if not isinstance(capability, dict) or capability.get("protocol") != PROTOCOL:
            return None, None, "coordinator_protocol_unavailable"
        if " " in identity["repo"] and capability.get("repo_spaces") != 1:
            return None, None, "coordinator_protocol_unavailable"
        if any(t not in LEGACY_TRANSITIONS for t in identity["until"]):
            if not isinstance(capability.get("transitions"), list) or not set(identity["until"]).issubset(capability["transitions"]):
                return None, None, "coordinator_protocol_unavailable"
        if getattr(args, "release_exclusive", False) and capability.get("release_exclusive") != 1:
            return None, None, "coordinator_protocol_unavailable"
        identity["coordinator_id"] = capability["coordinator_id"]
        validate_delegation(identity)
        native = requires_native_watch(identity["repo"], identity["until"])
        worktrees_cmd = native_worktrees_command(command) if native else None
        if native and worktrees_cmd is None:
            return None, None, "worktrees_command_unavailable"
        health = owner_request(prefix, "health")
        if (
            not isinstance(health.get("capabilities"), list)
            or NOTIFICATIONS not in health["capabilities"]
            or health.get("persistence_error") or health.get("delivery_error")
            or type(health.get("pid")) is not int or health["pid"] <= 0
        ):
            return None, None, "watch_protocol_unavailable"
        if worktrees_cmd is not None:
            if any(name not in health["capabilities"] for name in
                   ("native_snapshots/v1", "subscriber_cwd/v1", NATIVE_TARGET_MATCH)):
                return None, None, "watch_protocol_unavailable"
            deadline = time.monotonic() + 30.0  # Shared by the caller and owner reads.
            target = probe_native_ado_target(
                worktrees_cmd, identity["repo"], identity["number"],
                timeout=deadline - time.monotonic(),
            )
            remaining = deadline - time.monotonic()
            if target is None or remaining <= 0:
                return None, None, "native_observation_unavailable"
            # The resident owner reads in its own environment; it must agree before suspension.
            qualified = owner_request(
                prefix, "qualify-target", "--repo", identity["repo"],
                "--number", str(identity["number"]), "--worktrees-command", worktrees_cmd,
                "--expected-target-id", target, timeout=remaining,
            )
            if (qualified.get("matched") is not True or qualified.get("target_id") != target
                    or qualified.get("protocol") != NATIVE_TARGET_MATCH):
                return None, None, "native_observation_unavailable"
            _QUALIFIED_TARGETS[identity["preparation_id"]] = target
    except (OSError, RuntimeError, httpx.HTTPError, ValueError, KeyError, AttributeError):
        return None, None, "optional_owner_not_ready"
    return identity, prefix, "negotiated"


def callback_prefix(installation: dict[str, Any] | None) -> list[str]:
    from .install_paths import install_dir

    root = Path(installation["root"]) if installation else install_dir()
    suffix = "ps1" if os.name == "nt" else "sh"
    entry = root / "bin" / f"delegated-waiter-callback.{suffix}"
    resolver = entry.with_name(f"resolve-runtime.{suffix}")
    if not root.is_absolute() or not entry.is_file() or not resolver.is_file():
        raise ValueError("stable delegated callback entry unavailable")
    if os.name == "nt":
        host = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        # Slash options are accepted by Windows PowerShell and remain
        # positional to the PR owner's --notify-argv parser.
        return [str(host), "/NoProfile", "/NonInteractive", "/ExecutionPolicy", "Bypass",
                "/File", str(entry)]
    return ["/bin/sh", str(entry)]


def callback_argv(task_id: str, generation: int, identity: dict[str, Any]) -> list[str]:
    from .install_paths import install_dir

    return [
        *callback_prefix(identity.get("installation")),
        "hex:" + json.dumps({
            "task_id": task_id, "generation": generation, "delegation": identity,
            **({"legacy_root": str(install_dir())} if "installation" not in identity else {}),
        }, separators=(",", ":")).encode("utf-8").hex(),
    ]


def activate(args: Any, spec: Any, prepared: dict[str, Any], prefix: list[str],
             client_factory: Callable[..., Any]) -> dict[str, Any]:
    identity = prepared["delegation"]
    generation = int(prepared["generation"])
    argv = ["subscribe", "--repo", identity["repo"], "--number", str(identity["number"]),
            "--subscriber-id", identity["subscriber_id"], "--timeout", str(identity["timeout"]),
            "--acknowledged-notifications", "--notify-timeout", "30", "--json"]
    for transition in identity["until"]:
        argv += ["--until", transition]
    native = requires_native_watch(identity["repo"], identity["until"])
    target: str | None = None
    # Resolve the runtime at delivery, not registration: dormant subscriptions
    # outlive ordinary version-slot garbage collection.
    try:
        if native:
            worktrees_cmd = native_worktrees_command(spec.command)
            if worktrees_cmd is None:
                raise ValueError("worktrees_command_unavailable")
            target = (_QUALIFIED_TARGETS.pop(identity["preparation_id"], None)
                      or probe_native_ado_target(worktrees_cmd, identity["repo"], identity["number"]))
            if not target:
                raise ValueError("native_target_unavailable")
            argv += ["--worktrees-command", worktrees_cmd, "--expected-target-id", target]
        callback = callback_argv(spec.task_id, generation, identity)
        result = procutil.run_background_capture(
            [*prefix, "watch", *argv, "--notify-argv", *callback], timeout=30,
        )
        if result is None:
            raise RuntimeError("ambiguous_watch_registration")
        registration = json.loads(result.stdout)
        if (
            result.returncode or not isinstance(registration, dict)
            or registration.get("registered") is not True
            or registration.get("notification_protocol") != NOTIFICATIONS
            or (native and (
                registration.get("snapshot_protocol") != "agent-worktrees.pr-snapshot/v1"
                or registration.get("target_id") != target
            ))
        ):
            raise RuntimeError("ambiguous_watch_registration")
        armed_identity = {**identity, "registration_id": registration.get("registration_id")}
        validate_delegation(armed_identity, armed=True)
        with client_factory(args) as client:
            try:
                armed = client.arm_delegated_waiter(
                    spec.task_id, generation=generation, delegation=armed_identity,
                )
            except (OSError, RuntimeError, httpx.HTTPError):
                # An arm can commit before its HTTP acknowledgement is lost.
                current = client.delegated_preparation(spec.task_id, identity["preparation_id"])
                waiter = current.get("waiter")
                if (
                    current.get("coordinator_id") == identity["coordinator_id"]
                    and waiter and waiter["generation"] == generation
                    and waiter["state"] in ("active", "retired")
                    and waiter["delegation"] == armed_identity
                ):
                    return {"detached": True, "kind": "delegated", "waiter": waiter}
                raise RuntimeError("ambiguous_delegated_arm") from None
        if not armed.get("accepted"):
            raise RuntimeError("delegated_arm_rejected")
        return {"detached": True, "kind": "delegated", "waiter": armed["waiter"]}
    except (OSError, RuntimeError, subprocess.SubprocessError, httpx.HTTPError, ValueError, KeyError, TypeError):
        # No fallback after preparation: a registration may already exist.
        # Generation-fenced abort either wakes the exact preparation or refuses
        # an already active one, which recovery still owns. Late callbacks can
        # acknowledge that terminal generation without waking another task.
        recovery = "awaiting_generation_recovery"
        try:
            with client_factory(args) as client:
                aborted = client.abort_run_waiter(
                    spec.task_id, generation=generation,
                    message="PR delegation setup was uncertain. Re-check external state before retrying.",
                )
            if aborted.get("accepted"):
                recovery = "generation_aborted_with_wake"
        except (OSError, RuntimeError, httpx.HTTPError):
            pass
        return {"detached": False, "kind": "delegated", "error": "ambiguous_delegation_setup",
                "recovery": recovery, "waiter_generation": generation}
