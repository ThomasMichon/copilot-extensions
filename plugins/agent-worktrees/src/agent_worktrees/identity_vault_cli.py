"""Local setup and cache-only readiness for the optional PR identity layer."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from typing import Any

from . import identity_marker, identity_vault
from . import identity_vault_settings as settings

_VAULT_ACTIONS = {
    "database_unconfigured": "Configure the shared KeePass database through agent-vault first.",
    "database_unavailable": "Make the selected synchronized database available; do not initialize another key.",
    "context_invalid": "Check the selected vault context and explicitly replace invalid selection pins.",
    "confirmation_required": "First-owner initialization requires separate confirmation and both initialization flags.",
    "invalid_entry": "Select a complete valid common group/entry path.",
    "needs_unlock": "Unlock the selected vault explicitly or allow --prompt.",
    "entry_missing": "Synchronize the existing common entry; only a confirmed new owner may initialize it.",
    "malformed_key": "Preserve the malformed existing entry and investigate; do not replace the owner key.",
    "ambiguous_entry": "Resolve ambiguous vault entries before setup; no replacement key was requested.",
    "vault_read_failed": "Check the selected vault's authoritative read; a failed read is not absence.",
    "group_create_failed": "Check the selected vault's group creation and write permissions.",
    "operation_expired": "The vault operation expired; retry setup to reconcile authoritative state.",
    "creation_unconfirmed": "Reconcile the authoritative entry before retrying; never rotate or overwrite it.",
    "service_busy": "Retry after the current vault operation finishes.",
    "service_unavailable": "Start the selected vault independently through its owning lifecycle command, then retry setup.",
    "cache_unavailable": "Enable usable protected-cache support in the selected vault runtime.",
    "cache_read_failed": "Repair the selected protected cache without replacing the authoritative owner key.",
    "cache_update_failed": "Check protected-cache population and permissions; source configuration was not replaced.",
    "invalid_response": "Check the selected vault's compatible identity-key CLI/service interface.",
}


class VaultActionRequired(ValueError):
    def __init__(self, code: str):
        self.code = code if isinstance(code, str) and code in _VAULT_ACTIONS else "invalid_response"
        super().__init__(_VAULT_ACTIONS[self.code])


def add_parsers(sub: Any) -> None:
    parser = sub.add_parser("identity-vault", help="Set up, verify, or decode the shared vault-backed PR identity key")
    verbs = parser.add_subparsers(dest="identity_vault_command", required=True)
    for verb in ("status", "setup", "verify"):
        child = verbs.add_parser(verb)
        child.add_argument("--json", action="store_true")
        if verb != "verify":
            child.add_argument("--vault-argv", help="Exact agent-vault session-catalog argv as JSON")
            child.add_argument("--vault-context", help="Optional owning vault receipt from its source-qualified catalog")
            child.add_argument("--entry", default=None, help="Complete shared group/entry path")
        if verb == "setup":
            child.add_argument("--prompt", action="store_true", help="Explicitly allow a local vault unlock prompt")
            child.add_argument("--initialize-owner", action="store_true", help="First owner only: create an absent shared key")
            child.add_argument("--confirm-first-owner", action="store_true", help="Confirm this is the authoritative first copy, not an additional machine")
            child.add_argument(
                "--require-encrypted",
                action=argparse.BooleanOptionalAction,
                default=None,
                help="Refuse codename-mode PR publication unless enc= can be produced (preserves existing setting when omitted)",
            )
    dec = verbs.add_parser("decode", help="Decrypt an enc= token or source-attribution marker locally")
    dec.add_argument("token", help="Raw enc= token or full <!-- agent-worktrees:source ... --> marker")
    dec.add_argument("--json", action="store_true")


def _vault_json(
    argv: list[str], args: list[str], *, env: dict[str, str] | None = None,
    prompt: bool = False, timeout: float = 45, input_data: bytes | None = None,
) -> dict[str, Any]:
    status, raw = identity_vault._read_command_output(
        [*argv, *args], env=env, limit=32768, timeout=180 if prompt else timeout,
        input_data=input_data,
    )
    result = json.loads(raw)
    if not isinstance(result, dict) or type(result.get("version")) is not int or result["version"] != 1:
        raise ValueError("vault identity-key interface unavailable or incompatible")
    if status:
        raise VaultActionRequired(result.get("error", "invalid_response"))
    return result


def _discover_installed_vault() -> tuple[list[str], str | None, str | None] | None:
    """Resolve the installed agent-vault peer launcher without PATH lookup or activation."""
    from pathlib import Path
    from . import _peer_launch, peer_launch_adapter, reconcile

    bin_name = "agent-vault.cmd" if os.name == "nt" else "agent-vault"
    try:
        if "COPILOT_EXTENSIONS_CONTEXT" in os.environ:
            own = peer_launch_adapter.validate_context()
            if own is None:
                return None
            peer, _, _ = _peer_launch._resolve_peer(
                "agent-worktrees", Path(own["pluginRoot"]), own["installReceipt"], "agent-vault",
                allow_native=False,
            )
            payload_root = Path(peer["payloadRoot"])
            vault_context = str(peer.get("installReceipt") or "") or None
            runtime_root: str | None = None
        else:
            payload_root_opt = reconcile.core_installed_payload_dir("agent-vault")
            if payload_root_opt is None:
                return None
            installation = reconcile.resolve_runtime_installation("agent-vault", payload_root_opt)
            if (
                installation.actual_mode not in {"legacy", "application"}
                or installation.desired_mode != installation.actual_mode
                or installation.status != "ready" or installation.context is not None
            ):
                return None
            payload_root = payload_root_opt
            vault_context = None
            runtime_root = str(installation.runtime_root) if installation.runtime_root else None
        launcher = (payload_root / "bin" / bin_name).resolve()
        if not launcher.is_file():
            return None
        return [str(launcher)], vault_context, runtime_root
    except (OSError, ValueError, RuntimeError, ImportError):
        return None


def _candidate(args: argparse.Namespace) -> dict[str, Any] | None:
    if args.vault_argv is None:
        if args.vault_context is not None:
            raise ValueError("--vault-context requires --vault-argv; source changes must be explicit")
        if args.identity_vault_command != "setup":
            if args.entry is not None:
                raise ValueError("--entry/--vault-context requires --vault-argv; source changes must be explicit")
            return settings.load_settings()
        try:
            persisted = settings.load_settings()
        except (OSError, ValueError):
            persisted = None
        if persisted is not None and (args.entry is None or args.entry == persisted["entry"]):
            return persisted
        discovered = _discover_installed_vault()
        if discovered is None:
            return None
        argv, discovered_context, runtime_root = discovered
        argv = settings.validate_argv(argv)
        entry = settings.validate_entry(args.entry or identity_vault.DEFAULT_ENTRY)
        discover_env = settings.discovery_environment(discovered_context)
        if runtime_root:
            discover_env["AGENT_VAULT_HOME"] = runtime_root
        context = _vault_json(
            argv, ["identity-key", "context", "--json"],
            env=discover_env,
        )
        return settings.validate_settings({
            "version": 1, "argv": argv, "entry": entry, "env": context.get("env"),
        })
    argv = settings.validate_argv(json.loads(args.vault_argv))
    entry = settings.validate_entry(args.entry or identity_vault.DEFAULT_ENTRY)
    context = _vault_json(
        argv, ["identity-key", "context", "--json"],
        env=settings.discovery_environment(args.vault_context),
    )
    return settings.validate_settings({
        "version": 1, "argv": argv, "entry": entry, "env": context.get("env"),
    })


def _overrides(selected: dict[str, Any] | None) -> list[str]:
    conflicts = []
    if os.environ.get(identity_marker.KEY_ENV_VAR):
        conflicts.append(identity_marker.KEY_ENV_VAR)
    encoded = identity_vault.legacy_argv_override()
    if encoded is not None:
        try:
            matches = selected is not None and json.loads(encoded) == selected["argv"]
        except (ValueError, TypeError):
            matches = False
        if not matches:
            conflicts.append(identity_vault.ARGV_ENV)
        # Legacy argv overrides intentionally retain their ambient selection.
        # They cannot silently supersede a newly pinned source.
        conflicts.append("legacy-vault-environment-override")
    elif identity_vault.ENTRY_ENV in os.environ:
        conflicts.append(identity_vault.ENTRY_ENV)
    return conflicts


def _same_source(left: dict[str, Any] | None, right: dict[str, Any] | None) -> bool:
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    return all(left.get(k) == right.get(k) for k in ("version", "argv", "entry", "env"))


def _cache_ready(selected: dict[str, Any]) -> bool:
    return bool(identity_vault.load_cached_vault_keys(selected))


def _fresh_probe(selected: dict[str, Any] | None = None) -> dict[str, Any]:
    result = _vault_json(
        [sys.executable, "-m", "agent_worktrees.identity_vault_cli"],
        ["--probe"], input_data=json.dumps(selected).encode() if selected is not None else None,
        timeout=60,
    )
    if result != {"version": 1, "ready": True, "cache_only": True, "roundtrip": True}:
        raise ValueError("fresh-process shared-key verification failed")
    return result


def _probe() -> int:
    try:
        raw = sys.stdin.buffer.read(32769)
        if len(raw) > 32768:
            raise ValueError("oversized probe source")
        source = settings.validate_settings(json.loads(raw)) if raw else None
        keys = identity_vault.load_cached_vault_keys(source) if source is not None else identity_marker.load_identity_keys()
        key = keys[0] if keys else None
        payload = identity_marker.build_identity_payload(worktree_id="identity-readiness", machine="fixture")
        token = identity_marker.encrypt_identity_payload(payload, key=key) if key is not None else None
        ready = token is not None and identity_marker.decrypt_identity_payload(token, key=key) == payload
    except (OSError, ValueError, RuntimeError, identity_marker.IdentityMarkerError, subprocess.TimeoutExpired):
        ready = False
    print(json.dumps({"version": 1, "ready": ready, "cache_only": True, "roundtrip": ready}))
    return 0


def cmd_identity_vault(args: argparse.Namespace) -> int:
    try:
        verb = args.identity_vault_command
        if verb == "decode":
            from .identity_github_cli import _extract_token

            try:
                token = _extract_token(args.token)
            except ValueError as exc:
                raise identity_marker.IdentityMarkerError(str(exc)) from None
            payload = identity_marker.decrypt_identity_payload(token)
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0
        selected = settings.load_settings() if verb == "verify" else _candidate(args)
        conflicts = _overrides(selected)
        if verb == "status":
            cached = bool(selected and not conflicts and _cache_ready(selected))
            persisted = settings.load_settings()
            result = {
                "version": 1, "configured": persisted is not None,
                "invocation": bool(selected),
                "database": bool(selected and selected["env"].get("AGENT_VAULT_PINNED_CONTEXT")),
                "cache": cached, "overrides": conflicts,
                "require_encrypted": settings.require_encrypted_configured(),
                "ready": cached and _same_source(persisted, selected),
            }
        elif verb == "verify":
            if selected is None:
                raise ValueError("run identity-vault setup with the vault session-catalog argv first")
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            result = _fresh_probe()
        else:
            if selected is None:
                raise ValueError(
                    "setup requires an installed agent-vault peer or --vault-argv from the agent-vault session command catalog"
                )
            if conflicts:
                raise ValueError("conflicting identity overrides: " + ", ".join(conflicts))
            if args.initialize_owner != args.confirm_first_owner:
                raise ValueError("first-owner initialization requires both --initialize-owner and --confirm-first-owner")
            req_opt = getattr(args, "require_encrypted", None)
            effective_require = (
                settings.require_encrypted_configured()
                if req_opt is None
                else bool(req_opt)
            )
            command = ["identity-key", "setup", "--entry", selected["entry"], "--require-running", "--json"]
            if args.prompt:
                command.append("--prompt")
            if args.initialize_owner:
                command.extend(["--initialize-owner", "--confirm-first-owner"])
            provisioned = _vault_json(
                selected["argv"], command, env=settings.source_environment(selected),
                prompt=args.prompt, timeout=125,
            )
            if provisioned.get("status") not in ("reused", "created") or provisioned.get("cached") is not True:
                raise ValueError("vault did not confirm protected-cache population; run the vault identity-key setup directly")
            _fresh_probe(selected)
            if effective_require:
                settings.save_policy(require_encrypted=True)
                settings.save_settings(selected)
            else:
                settings.save_settings(selected)
                if req_opt is False:
                    settings.save_policy(require_encrypted=False)
            result = {
                "version": 1, "configured": True, "ready": True,
                "key": provisioned["status"],
            }
            if req_opt is not None or effective_require:
                result["require_encrypted"] = effective_require
        print(json.dumps(result) if args.json else
              "Shared PR identity ready." if result["ready"] else
              "Shared PR identity not ready; inspect identity-vault status --json and run setup.")
        return 0 if result["ready"] else 2
    except (OSError, ValueError, RuntimeError, identity_marker.IdentityMarkerError, subprocess.TimeoutExpired) as exc:
        # Backend stdout/stderr and arbitrary exception payloads are never
        # reflected: an adapter may have emitted credential-bearing output.
        known = (
            "conflicting identity overrides:", "first-owner initialization requires",
            "setup requires ", "run identity-vault setup",
            "--entry/--vault-context requires --vault-argv",
            "--vault-context requires --vault-argv",
            "Windows vault argv cannot execute .ps1 directly",
        )
        is_safe = (
            isinstance(exc, (VaultActionRequired, identity_marker.IdentityMarkerError))
            or str(exc).startswith(known)
        )
        message = str(exc) if is_safe else (
            "Vault identity setup/read failed. Check the selected vault's identity-key "
            "context/setup commands; unlock explicitly or opt into --prompt. "
            "Existing source configuration was not replaced."
        )
        failure = {
            "version": 1, "ready": False,
            "error": (
                exc.code if isinstance(exc, VaultActionRequired)
                else "decode_failed" if isinstance(exc, identity_marker.IdentityMarkerError)
                else "configuration_or_adapter_error"
            ),
            "message": message,
        }
        print(json.dumps(failure) if args.json else message,
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    if sys.argv[1:] != ["--probe"]:
        raise SystemExit("internal readiness probe requires --probe")
    raise SystemExit(_probe())
