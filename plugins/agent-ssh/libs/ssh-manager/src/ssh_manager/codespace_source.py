"""CodespaceConfigSource -- a ``ConfigSource`` for GitHub Codespaces.

Wraps ``gh codespace ssh --config`` (a plain ``gh`` CLI call -- no
``agent-codespaces`` dependency) to produce an :class:`SSHConfig` the
ConnectionManager and the :class:`~ssh_manager.forward.LocalForward` can use.
Living in the shared ssh-manager lib lets **both** the agent-bridge daemon (which
cannot import agent-codespaces) and agent-codespaces build a codespace SSH config
from one implementation.

The generated config already carries the ``gh cs ssh --stdio`` ``ProxyCommand``;
we write it to a file for ``ssh -F`` and strip gh's ControlMaster defaults (the
manager / forward own multiplexing).
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from .config_sources import SSHConfig

log = logging.getLogger("ssh-manager.codespace")

# Default host-side dir for generated codespace SSH config files.
_DEFAULT_CONFIG_DIR = Path.home() / ".ssh-manager" / "codespace-config"

# Successive timeouts: first is short (already-running CS), later ones tolerate a
# Shutdown CS cold-starting during ``gh codespace ssh --config`` (60-120s).
_FETCH_TIMEOUTS: tuple[int, ...] = (30, 60, 90)


def _creation_flags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


class CodespaceConfigSource:
    """ConfigSource that wraps ``gh codespace ssh --config`` for one CodeSpace."""

    def __init__(
        self,
        codespace_name: str,
        *,
        config_dir: Path | str | None = None,
        gh_env: dict[str, str] | None = None,
    ) -> None:
        self._codespace_name = codespace_name
        self._config_dir = Path(config_dir) if config_dir else _DEFAULT_CONFIG_DIR
        self._config: SSHConfig | None = None
        # Optional environment for the ``gh`` subprocess -- lets agent-codespaces
        # pin ``gh codespace ssh --config`` to the account that owns this
        # CodeSpace (multi-account: GH_TOKEN). None => inherit the ambient env.
        self._gh_env = gh_env

    @property
    def codespace_name(self) -> str:
        return self._codespace_name

    @property
    def gh_env(self) -> dict[str, str] | None:
        """The pinned ``gh`` subprocess environment, or ``None`` (ambient).

        Read by :class:`~ssh_manager.manager.ConnectionManager` (duck-typed
        via ``getattr(config_source, "gh_env", None)``, so a plain
        ``ConfigSource`` without this property is unaffected) and threaded
        onto every SSH subprocess for the resulting connection -- not just
        this source's own ``gh codespace ssh --config`` fetch. Without this,
        the config fetch could be correctly pinned to the CodeSpace's owning
        account while the actual connection (and, on Windows, the embedded
        ProxyCommand's ``gh cs ssh --stdio`` child) silently fell back to
        the ambient/active ``gh`` account -- a confusing 404 ("getting full
        codespace details") whenever that ambient account differs from the
        CodeSpace's owner.
        """
        return self._gh_env

    def get_ssh_config(self) -> SSHConfig:
        if self._config is not None:
            return self._config
        return self.refresh()

    def refresh(self) -> SSHConfig:
        raw = self._fetch_gh_config()
        parsed = self._parse_ssh_config(raw)
        config_path = self._write_config_file(raw)
        self._config = SSHConfig(
            host_alias=parsed["host_alias"],
            user=parsed.get("user"),
            identity_file=parsed.get("identity_file"),
            proxy_command=parsed.get("proxy_command"),
            config_file=str(config_path),
            extra_options=parsed.get("extra_options", {}),
            process_env=self._gh_env,
        )
        return self._config

    def _fetch_gh_config(self) -> str:
        from .dial_log import Dial, account_of

        args = ["gh", "codespace", "ssh", "--config", "-c", self._codespace_name]
        last_error: Exception | None = None
        account = account_of(self._gh_env)
        for attempt, timeout in enumerate(_FETCH_TIMEOUTS, 1):
            # One dial-log line per attempt (it can cold-start a stopped CodeSpace).
            with Dial(self._codespace_name, "config_fetch", attempt=attempt, account=account) as dial:
                try:
                    result = subprocess.run(
                        args, capture_output=True, text=True, timeout=timeout,
                        creationflags=_creation_flags(), env=self._gh_env,
                    )
                except FileNotFoundError:
                    dial.outcome, dial.reason = "error", "gh CLI not found"
                    raise RuntimeError(
                        "gh CLI not found. Install it: https://cli.github.com/"
                    ) from None
                except subprocess.TimeoutExpired:
                    dial.outcome, dial.reason = "timeout", f"no answer in {timeout}s"
                    log.info(
                        "gh codespace ssh --config attempt %d/%d timed out (%ds) "
                        "for %s (CodeSpace may be starting)",
                        attempt, len(_FETCH_TIMEOUTS), timeout, self._codespace_name,
                    )
                    last_error = RuntimeError(
                        f"Timed out fetching SSH config for codespace "
                        f"{self._codespace_name} after {attempt} attempt(s)."
                    )
                    continue
                if result.returncode != 0:
                    from .command_retry import TRANSIENT_SSH_STDERR

                    stderr = (result.stderr or "").strip()
                    dial.stderr = stderr
                    last_error = RuntimeError(
                        f"gh codespace ssh --config failed (rc={result.returncode}): {stderr}"
                    )
                    # A dev-tunnel reset is recorded as transient (even on the last
                    # attempt) and retried while attempts remain; a genuine gh error
                    # (unknown CodeSpace, auth) fails at once.
                    transient = bool(TRANSIENT_SSH_STDERR.search(stderr))
                    dial.outcome = "transient" if transient else "error"
                    dial.reason = f"rc={result.returncode}"
                    if not (transient and attempt < len(_FETCH_TIMEOUTS)):
                        raise last_error
                    log.info(
                        "gh codespace ssh --config attempt %d/%d hit a transient "
                        "tunnel error for %s; retrying: %s",
                        attempt, len(_FETCH_TIMEOUTS), self._codespace_name, stderr[:200],
                    )
                else:
                    dial.outcome = "ok"
                    return result.stdout
            time.sleep(2.0 * attempt)
        raise last_error  # type: ignore[misc]

    @staticmethod
    def _parse_ssh_config(raw: str) -> dict[str, Any]:
        result: dict[str, Any] = {"extra_options": {}}
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            host_match = re.match(r"^Host\s+(.+)$", line, re.IGNORECASE)
            if host_match:
                result["host_alias"] = host_match.group(1).strip()
                continue
            kv = re.match(r"^(\w+)\s+(.+)$", line) or re.match(r"^(\w+)=(.+)$", line)
            if not kv:
                continue
            key, value = kv.group(1), kv.group(2).strip()
            kl = key.lower()
            if kl == "user":
                result["user"] = value
            elif kl == "proxycommand":
                result["proxy_command"] = value
            elif kl == "identityfile":
                result["identity_file"] = value
            elif kl in ("controlmaster", "controlpath", "controlpersist"):
                pass  # the manager / forward own multiplexing
            else:
                result["extra_options"][key] = value
        if "host_alias" not in result:
            raise RuntimeError(
                f"Could not parse Host from gh codespace ssh --config:\n{raw}"
            )
        return result

    def _write_config_file(self, raw_config: str) -> Path:
        self._config_dir.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^\w\-.]", "_", self._codespace_name)
        path = self._config_dir / f"{safe}.config"
        path.write_text(raw_config)
        return path
