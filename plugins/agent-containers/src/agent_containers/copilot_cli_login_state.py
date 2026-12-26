"""Host Copilot CLI login diagnosis and user-facing recovery guidance."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal


def parse_copilot_cli_config(raw: str) -> object:
    """Parse a Copilot CLI config.json body after stripping leading `//` comment lines."""
    cleaned = "\n".join(
        line for line in raw.splitlines() if not line.strip().startswith("//")
    )
    return json.loads(cleaned)


def copilot_cli_config_is_pinned(config_path: Path | str | None) -> bool:
    """True when an explicit path or env override pins the Copilot CLI config location."""
    return config_path is not None or bool(os.environ.get("AGENT_CONTAINERS_COPILOT_CLI_CONFIG"))


@dataclass(frozen=True)
class HostCopilotLoginDiagnosis:
    state: Literal["logged_in_storage_unavailable", "config_unreadable", "config_malformed", "absent"]
    storage_reason: str = ""
    storage_supported: bool = False


def diagnose_host_copilot_cli_login(
    account: str,
    config_path: Path | str | None = None,
    *,
    default_config_path: Path | None = None,
) -> HostCopilotLoginDiagnosis:
    """Explain a failed token lookup without querying the credential store again."""
    if config_path is not None:
        path = Path(config_path)
    elif default_config_path is not None:
        path = default_config_path
    else:
        from .resolver import copilot_cli_config_path

        path = copilot_cli_config_path()
    try:
        raw = path.read_text(encoding="utf-8", errors="ignore")
    except FileNotFoundError:
        return HostCopilotLoginDiagnosis("absent")
    except OSError:
        return HostCopilotLoginDiagnosis("config_unreadable")
    if not raw.strip():
        return HostCopilotLoginDiagnosis("absent")
    try:
        data = parse_copilot_cli_config(raw)
    except json.JSONDecodeError:
        return HostCopilotLoginDiagnosis("config_malformed")
    if not isinstance(data, dict):
        return HostCopilotLoginDiagnosis("config_malformed")
    auth_tokens = data.get("authTokens")
    if auth_tokens is not None and not isinstance(auth_tokens, dict):
        return HostCopilotLoginDiagnosis("config_malformed")
    users = data.get("loggedInUsers")
    if users is not None and not isinstance(users, list):
        return HostCopilotLoginDiagnosis("config_malformed")
    if not users or not any(
        isinstance(entry, dict)
        and entry.get("host") in ("https://github.com", "https://github.com/")
        and isinstance(login := entry.get("login"), str)
        and login.casefold() == account.casefold()
        for entry in users
    ):
        return HostCopilotLoginDiagnosis("absent")
    if copilot_cli_config_is_pinned(config_path):
        reason = "the explicit config path disables OS credential store fallback"
        supported = False
    elif sys.platform == "win32":
        reason = "Windows Credential Manager had no readable entry"
        supported = True
    else:
        reason = "OS credential store fallback is not supported on this platform"
        supported = False
    return HostCopilotLoginDiagnosis("logged_in_storage_unavailable", reason, storage_supported=supported)


def copilot_cli_account_missing_hint(
    account: str, container_name: str, *, diagnosis: HostCopilotLoginDiagnosis | None = None,
) -> str:
    """Shared launch guidance when no token was found for the configured account."""
    prefix = f"copilot_cli_account is set to '{account}' but "
    bootstrap = f"`agent-containers copilot-login {container_name} --account {account}`"
    if diagnosis is not None:
        if diagnosis.state == "config_unreadable":
            return prefix + "the host Copilot CLI config could not be read -- check file access"
        if diagnosis.state == "config_malformed":
            return (
                prefix + "the host Copilot CLI config is malformed -- expected a JSON object "
                "with valid `loggedInUsers` and `authTokens` collections"
            )
        if diagnosis.state == "logged_in_storage_unavailable":
            base = (
                prefix + f"'{account}' is listed as signed in (loggedInUsers) in the host "
                "Copilot CLI config. No token was present in authTokens and the host "
                f"credential store could not supply one: {diagnosis.storage_reason}. "
            )
            if diagnosis.storage_supported:
                return (
                    base + f"Check Windows Credential Manager, run `copilot login` as {account} "
                    f"on this host to refresh the stored credential, or run {bootstrap} "
                    "from an interactive terminal."
                )
            return (
                base + "Repeating `copilot login` on this host will not resolve this "
                f"credential-storage compatibility gap. Check the host credential store or run "
                f"{bootstrap} from an interactive terminal."
            )
    return (
        prefix + f"no matching Copilot CLI login was found on this host -- run `copilot login` "
        f"as {account} on this host, or {bootstrap} from an interactive terminal "
        "to bootstrap one via device-code auth inside the container"
    )
