"""Per-repo gh account resolution for host-side ``gh`` operations.

The multi-account seam.  agent-codespaces' host-side ``gh`` calls (``gh
codespace list/create/delete/stop/ssh``, ``gh api``) must run under the ``gh``
account that can access the *target repo's* GitHub org -- not whatever account
happens to be active in the ``gh`` keyring.  With two accounts backing
different repos (for example ``operator-public`` for selected public repos and
``operator-work`` for work repos), running under the wrong one hides/《403》s the other
org's CodeSpaces entirely (#195, #190).

The owner->login mapping is owned by **agent-worktrees** (its ``repos.yaml``
``account_map`` + ``accounts.yaml`` catalog).  This module shells out to
``agent-worktrees repos account-for <owner/name>`` -- loose coupling, because
each plugin has its own venv and a cross-plugin Python import is fragile -- and
mints a per-account ``GH_TOKEN`` via ``gh auth token --user <login>`` for the
subprocess environment.

Without a resolved identity preference, ambient authentication remains available.
Named store lookups ignore inherited tokens; an inherited token is reusable only
after the existing identity verifier confirms the selected account.
With explicit context, lookups use the same-cell peer boundary; rejected
receipts propagate and cannot select ambient authentication.
"""

from __future__ import annotations

import functools
import json
import logging
import os
import shutil
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass, field

from agent_procutil import no_window_flags

from . import worktrees
from ._peer_launch import ContextRefused

log = logging.getLogger("agent-codespaces")


class AccountInventoryError(RuntimeError):
    """A requested account snapshot is unavailable, not confirmed empty."""


@dataclass(frozen=True)
class AccountInventory:
    accounts: tuple[str, ...] = ()
    repositories: dict[str, str | None] = field(default_factory=dict)
    owners: dict[str, str | None] = field(default_factory=dict)
    unmapped_owner_fallback: bool = False
    default_account: str | None = None

    def remapped_owner_target(self, name: str) -> str | None:
        """Mapped login when ``name`` is a repo owner (e.g. org) routed to another login."""
        if not name:
            return None
        key = name.casefold()
        if any(login.casefold() == key for login in self.accounts):
            return None
        mapped = self.owners.get(key)
        if mapped and mapped.casefold() != key:
            return mapped
        return None

    def is_remapped_owner(self, name: str) -> bool:
        """True when ``name`` is a mapped repo owner routed to a different login."""
        return self.remapped_owner_target(name) is not None

    def account_for(self, target: str) -> str | None:
        key = target.casefold() if "/" in target else target
        if key in self.repositories:
            return self.repositories[key]
        owner = target.split("/", 1)[0]
        if owner.casefold() in self.owners:
            return self.owners[owner.casefold()]
        if self.default_account:
            return self.default_account
        if self.unmapped_owner_fallback:
            return owner or None
        return _legacy_account_for_repo(target)


def _creation_flags() -> int:
    return no_window_flags()


def _agent_worktrees_bin() -> str | None:
    """Locate the ``agent-worktrees`` CLI on PATH, or None."""
    return shutil.which("agent-worktrees")  # marketplace-isolation: allow _lookup uses this only without explicit installation context


def account_for_repo(slug: str | None) -> str | None:
    """Resolve through a fresh, policy-qualified account snapshot."""
    if worktrees.explicit_context():
        worktrees.validate_context()
    if not slug:
        return None
    return account_inventory().account_for(slug)


def _legacy_account_for_repo(slug: str | None) -> str | None:
    """Resolve a legacy target afresh without retaining old owner-derived hints."""
    if worktrees.explicit_context():
        worktrees.validate_context()
    if not slug:
        return None
    result = _lookup("repos", "account-for", slug)
    if result is None:
        return None
    if result.returncode != 0:
        return None
    login = result.stdout.strip()
    return login or None


def token_for_account(login: str | None, *, fresh: bool = False) -> str | None:
    """Keep context isolation; observation waves can bypass the process cache."""
    explicit = worktrees.explicit_context()
    if explicit:
        worktrees.validate_context()
    if login:
        from .picker_auth import credential_token

        provider_token = credential_token(login)
        if provider_token is not None:
            return provider_token
    if explicit or fresh:
        return _token_for_account.__wrapped__(login)
    return _token_for_account(login)


def _isolated_gh_env() -> dict[str, str]:
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() not in {
            "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
            "GH_DEBUG", "GH_FORCE_TTY",
        }
    }
    environment.update(GH_HOST="github.com", GH_PROMPT_DISABLED="1")
    return environment


def is_account_confirmed_unauthenticated(login: str | None) -> bool:
    """True only when ``login`` is affirmatively absent from all local auth stores.

    Timeouts, subprocess launch errors, missing ``gh``, provider-backed tokens,
    or ambient env tokens return ``False`` (unknown or authenticated, never
    confirmed absent).
    """
    if not login:
        return False
    try:
        from .picker_auth import credential_token

        if credential_token(login) is not None:
            return False
    except Exception:
        return False
    ambient = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if ambient:
        try:
            from .allocation import _environment_context

            ambient_login, _ = _environment_context(ambient, timeout=5)
        except Exception:
            return False
        if ambient_login.casefold() == login.casefold():
            return False
    if shutil.which("gh") is None:
        return False
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com", "--user", login],
            capture_output=True, text=True, timeout=5,
            creationflags=_creation_flags(),
            env=_isolated_gh_env(),
        )
    except Exception:
        return False
    if result.returncode == 0 and result.stdout.strip():
        return False
    combined = f"{result.stdout}\n{result.stderr}".lower()
    return "no oauth token found" in combined or "not logged in" in combined


@functools.lru_cache(maxsize=64)
def _token_for_account(login: str | None) -> str | None:
    """Mint a GitHub.com token for ``login``, independent of ambient ``GH_HOST``.

    Returns None when ``gh`` is unavailable or ``login`` is not an
    authenticated ``gh`` account. Unavailability does not select another identity.
    """
    if not login or shutil.which("gh") is None:
        return None
    try:
        result = subprocess.run(
            ["gh", "auth", "token", "--hostname", "github.com", "--user", login],
            capture_output=True, text=True, timeout=10,
            creationflags=_creation_flags(),
            env=_isolated_gh_env(),
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def env_for_account(login: str | None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an env dict authenticating ``gh`` as ``login``.

    A copy of ``base`` (default ``os.environ``) with ``GH_TOKEN`` set to the
    account's token when one can be minted.  ``gh`` prefers ``GH_TOKEN`` over
    the keyring active account, so this pins the subprocess to ``login``
    without a global ``gh auth switch``. Only an unpinned identity preserves
    ambient authentication without verification.
    """
    env = dict(base if base is not None else os.environ)
    if not login:
        return env
    from .allocation import verified_account_token

    token = verified_account_token(login)
    if token:
        # GH_TOKEN wins in gh; drop a stale GITHUB_TOKEN so it can't shadow it.
        env["GH_TOKEN"] = token
        env["GH_HOST"] = "github.com"
        env.pop("GITHUB_TOKEN", None)
    else:
        raise RuntimeError(
            f"Selected CodeSpace credential for '{login}' is unavailable; no ambient fallback."
        )
    return env


def env_for_repo(slug: str | None, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return an env dict authenticating ``gh`` as the account for ``slug``."""
    return env_for_account(account_for_repo(slug), base)


def active_account(host: str = "github.com", *, timeout: float = 10.0) -> str | None:
    """Return gh's active account for ``host`` without changing global auth."""
    try:
        result = subprocess.run(
            [
                "gh", "auth", "status", "--active",
                "--hostname", host, "--json", "hosts",
            ],
            capture_output=True,
            text=True,
            timeout=timeout,
            creationflags=_creation_flags(),
        )
    except Exception:
        return None
    # A failed API check can make gh exit nonzero while its JSON still names
    # the active login, so parse whatever it printed.
    try:
        data = json.loads(result.stdout or "{}")
    except Exception:
        return None
    entries = ((data.get("hosts") or {}).get(host) or []) if isinstance(data, dict) else []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        # The configured active login, even if gh's API check timed out or
        # errored: account selection must not depend on that probe (the
        # credential preflight reports whether the account is usable).
        if entry.get("active") is True:
            login = str(entry.get("login") or "").strip()
            return login or None
    return None


def credential_account_for_codespace(name: str) -> str | None:
    """Account to pass as github.com credential username for this connection.

    The persisted binding is authoritative: an unreadable binding (lock
    contention) is unknown, not absent, so this returns None rather than guess
    the ambient account (matching :func:`fast_credential_account_for_codespace`).
    With no binding, the existing CodeSpace resolver runs; ``None`` there means
    this CodeSpace is operated through ambient gh auth, so use gh's active account.
    """
    from . import account_binding

    try:
        bound = account_binding.bound_account_or_raise(name)
    except Exception:
        log.warning("CodeSpace %s account binding is unavailable; not guessing an account", name)
        return None
    if bound:
        return bound
    try:
        from .lifecycle import account_for_codespace

        account = account_for_codespace(name)
    except ContextRefused:
        raise
    except Exception:
        account = None
    return account or active_account()


def fast_credential_account_for_codespace(
    name: str, *, timeout: float = 3.0, resolve_timeout: float = 8.0,
) -> str | None:
    """Account for launch env (incl. daemon-restart recovery, which reaches here
    without the namespace readiness step that normally writes the binding).

    The binding is authoritative. A missing binding is not proof of ambient
    ownership (it may predate bindings), so a bounded live listing resolves it:
    a mapped owner is bound and returned; the active account is used only when
    the listing shows the CodeSpace under ambient auth. An unreadable binding,
    a failed or slow listing, or a CodeSpace the listing doesn't show returns
    None -- no account named, never a guess."""
    deadline = time.monotonic() + max(0.1, timeout)
    from . import account_binding

    try:
        account = account_binding.bound_account_or_raise(
            name, timeout=max(0.1, deadline - time.monotonic()))
    except Exception:
        log.warning("CodeSpace %s account binding is unavailable; not guessing an account", name)
        return None
    if account:
        return account
    owner = _discover_owner(name, resolve_timeout)
    if owner is None:
        log.warning("CodeSpace %s owner is unresolved; not naming a GitHub account", name)
        return None
    if owner:
        return owner
    return active_account(timeout=max(0.1, min(timeout, resolve_timeout)))


def _discover_owner(name: str, timeout: float) -> str | None:
    """The listed owner of ``name`` (bound on discovery), ``""`` when it is
    listed under ambient auth, or None when unknown within ``timeout``."""
    import threading

    result: list[str | None] = [None]

    def run() -> None:
        try:
            from . import account_binding
            from .lifecycle import list_codespaces

            for cs in list_codespaces():
                if cs.name == name:
                    if cs.account:
                        account_binding.bind(name, cs.account, cs.repository)
                    result[0] = cs.account or ""
                    return
        except Exception:
            log.debug("CodeSpace %s owner discovery failed", name, exc_info=True)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(max(0.1, timeout))
    return None if worker.is_alive() else result[0]


def mapped_accounts() -> tuple[str, ...]:
    """Keep namespaced account reads fresh across cells and receipt changes."""
    if worktrees.explicit_context():
        return _mapped_accounts.__wrapped__()
    return _mapped_accounts()


def account_inventory() -> AccountInventory:
    """Read fresh routing once per discovery call, never across calls."""
    if worktrees.explicit_context():
        worktrees.validate_context()
    return _account_inventory()


_LOOKUP_TIMEOUT_SECONDS = 10
# The full resolution snapshot routinely takes 7-10s on a loaded host; a
# timeout there fails every CodeSpace lookup, so give it real headroom.
_SNAPSHOT_TIMEOUT_SECONDS = 30


def _lookup(*args: str, strict: bool = False) -> subprocess.CompletedProcess[str] | None:
    from . import consumer_telemetry as ct

    explicit = worktrees.explicit_context()
    timeout = _SNAPSHOT_TIMEOUT_SECONDS if strict else _LOOKUP_TIMEOUT_SECONDS
    started = ct.clock()
    try:
        if explicit:
            result = worktrees.run(*args, timeout=timeout)
        else:
            aw = _agent_worktrees_bin()
            if not aw:
                return None
            result = subprocess.run(
                [aw, *args], capture_output=True, text=True, timeout=timeout,
                creationflags=_creation_flags(),
            )
        if strict and getattr(result, "returncode", 1) != 0:
            ct.note(
                "account_resolution", "failure", "account_unresolved",
                started=started, limit_ms=timeout * 1000,
            )
        return result
    except ContextRefused as exc:
        # The same-cell adapter wraps its own spawn failure or timeout; observe
        # the underlying cause, then let the refusal propagate unchanged.
        if strict:
            ct.note("account_resolution", *(
                ("timeout", "snapshot_timeout")
                if isinstance(exc.__cause__, subprocess.TimeoutExpired)
                else ("failure", "account_unresolved")
            ), started=started, limit_ms=timeout * 1000)
        raise
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        if strict:
            ct.note("account_resolution", *(
                ("timeout", "snapshot_timeout") if isinstance(exc, subprocess.TimeoutExpired)
                else ("failure", "account_unresolved")
            ), started=started, limit_ms=timeout * 1000)
            if isinstance(exc, subprocess.TimeoutExpired):
                reason = f"invocation timed out after {exc.timeout:g} seconds"
            elif isinstance(exc, UnicodeError):
                reason = "output decoding failed"
            elif isinstance(exc, OSError):
                reason = "process launch failed"
            else:
                reason = "subprocess failed"
            raise AccountInventoryError(
                f"agent-worktrees account resolution snapshot is unavailable: {reason}",
            ) from exc
        if explicit:
            raise ContextRefused(
                "Same-cell worktrees account lookup is unavailable",
            ) from exc
        return None


@functools.lru_cache(maxsize=1)
def _mapped_accounts() -> tuple[str, ...]:
    """Distinct gh logins in the agent-worktrees ``account_map``.

    The candidate set for cross-account CodeSpace discovery: to see a CodeSpace
    owned by a non-active account we must ``gh codespace list`` under each
    mapped account's token and merge.  Returns an empty tuple when no map
    exists (caller then lists under the ambient account only -- today's
    behavior).
    """
    return account_inventory().accounts


def _account_inventory() -> AccountInventory:
    from . import consumer_telemetry as ct

    started = ct.clock()
    result = _lookup("repos", "account", "list", "--json", "--with-resolutions", strict=True)
    if result is None:
        return AccountInventory()
    if result.returncode != 0:
        raise AccountInventoryError(
            "agent-worktrees could not read its account resolution snapshot "
            f"(exit status {result.returncode})",
        )
    # A zero exit is resolved only once the snapshot itself validates.
    limit_ms = _SNAPSHOT_TIMEOUT_SECONDS * 1000
    try:
        inventory = _parse_account_inventory(result)
    except AccountInventoryError:
        ct.note(
            "account_resolution", "failure", "account_unresolved",
            started=started, limit_ms=limit_ms,
        )
        raise
    ct.note("account_resolution", "success", "none", started=started, limit_ms=limit_ms)
    return inventory


def _parse_account_inventory(result: subprocess.CompletedProcess[str]) -> AccountInventory:
    try:
        data = json.loads(result.stdout)
    except (ValueError, TypeError) as exc:
        raise AccountInventoryError("agent-worktrees returned malformed account inventory") from exc
    if not isinstance(data, dict):
        raise AccountInventoryError("agent-worktrees returned a non-object account inventory")
    raw = data.get("account_map")
    if not isinstance(raw, dict) or not all(
        isinstance(owner, str) and owner.strip()
        and isinstance(login, str) and login.strip()
        for owner, login in raw.items()
    ):
        raise AccountInventoryError("agent-worktrees returned malformed account mapping")
    repositories: dict[str, str | None] = {}
    owners: dict[str, str | None] = {}
    supported = (
        isinstance(data, dict) and type(data.get("resolution_version")) is int
        and data["resolution_version"] == 1
    )
    preferred = data.get("default_account")
    if preferred is not None and (
        not isinstance(preferred, str) or not preferred
        or any(char.isspace() for char in preferred)
    ):
        raise AccountInventoryError("agent-worktrees returned a malformed preferred account")
    if preferred is not None and (
        not supported or data.get("unmapped_owner_fallback") is not False
    ):
        raise AccountInventoryError("agent-worktrees preferred account contract is unsupported")
    if any(
        owner.casefold() == "github.com:*"
        and login.casefold() != (preferred or "").casefold()
        for owner, login in raw.items()
    ):
        raise AccountInventoryError("agent-worktrees preferred account contract is unsupported")
    if supported:
        for name, destination in (
            ("repository_accounts", repositories), ("owner_accounts", owners),
        ):
            values = data.get(name)
            if not isinstance(values, dict) or not all(
                isinstance(key, str) and (value is None or isinstance(value, str))
                for key, value in values.items()
            ):
                raise AccountInventoryError(
                    "agent-worktrees returned malformed account resolution metadata",
                )
            for key, value in values.items():
                normalized = key.casefold() if name == "owner_accounts" or "/" in key else key
                if normalized in destination and destination[normalized] != value:
                    raise AccountInventoryError(
                        "agent-worktrees returned conflicting account resolution metadata",
                    )
                destination[normalized] = value
    candidates = [preferred, *raw.values()]
    seen: list[str] = []
    seen_keys: set[str] = set()
    for login in candidates:
        if login and login.casefold() not in seen_keys:
            seen.append(login)
            seen_keys.add(login.casefold())
    return AccountInventory(
        tuple(seen), repositories, owners,
        supported and data.get("unmapped_owner_fallback") is True,
        preferred,
    )


def clear_caches() -> None:
    """Drop memoized lookups (test hook / after an auth change)."""
    _token_for_account.cache_clear()
    _mapped_accounts.cache_clear()
