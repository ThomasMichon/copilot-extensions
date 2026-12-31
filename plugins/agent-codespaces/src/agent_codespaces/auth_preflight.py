"""Post-connect remote-domain auth verification.

After a CodeSpace SSH session is established, the relay forwards git-credential
requests back to the host's Git Credential Manager. If the host has no local
auth for a remote's domain, a ``git fetch`` inside the CodeSpace would fail --
ideally fast (the relay now returns ``quit=1``), but the failure is far more
useful if surfaced *up front* rather than discovered mid-fetch.

This module lists the remote workspace's git remotes, extracts their domains,
and verifies the host has local auth for each domain by probing the same
``GitCredentialSource`` the relay uses (non-interactive, fail-fast). Domains
with no resolvable local credential are reported so the caller can fix auth
(e.g. ``az login`` / GCM sign-in) before the agent starts working.
"""

from __future__ import annotations

import logging
import re
import subprocess
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from collections.abc import Awaitable, Callable, Iterator
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from agent_procutil import no_window_flags
from credential_relay.sources.git_credential import GitCredentialSource

from ._relay_credential_probe import (
    discover_serving_relay_port as _discover_serving_relay_port,
    parse_relay_kv as _parse_relay_kv,
    probe_serving_relay_github_credential as _probe_serving_relay_github_credential,
    username_matches_bound_account as _username_matches_bound_account,
)
from .config import DOTFILES_DIR

if TYPE_CHECKING:
    from .account_binding import AccountBinding
    from .lifecycle import CodespaceInfo

log = logging.getLogger("agent-codespaces.auth-preflight")

GITHUB_CREDENTIAL_UNAVAILABLE = "github-credential-unavailable"
GITHUB_CREDENTIAL_AMBIGUOUS = "github-credential-ambiguous"

# Remote command that prints the git remotes of both repos a session touches:
# the workspace/product checkout (preferring the reliable $VM_REPO_PATH set by
# many codespaces devcontainers, falling back to $PWD) AND the account dotfiles
# checkout (so its host -- usually github.com -- is auth-verified too). Bounded;
# never prompts; missing checkouts contribute nothing.
REMOTE_LIST_COMMAND = (
    "{ "
    'git -C "${VM_REPO_PATH:-$PWD}" remote -v 2>/dev/null; '
    f'git -C "{DOTFILES_DIR}" remote -v 2>/dev/null; '
    "git remote -v 2>/dev/null; "
    "} || true"
)


_GH_STATUS_ACCOUNT_PATTERN = r"[A-Za-z0-9_][A-Za-z0-9_-]*"
_GH_STATUS_ACCOUNT_RE = re.compile(rf"\baccount\s+({_GH_STATUS_ACCOUNT_PATTERN})")
_GH_STATUS_FAILURE_RE = re.compile(
    rf"(failed to|timeout trying to) log in to \S+ account\s+({_GH_STATUS_ACCOUNT_PATTERN})",
    re.IGNORECASE,
)


def parse_gh_status_account(line: str) -> str | None:
    """Extract the full GitHub login token from a ``gh auth status`` account line."""
    match = _GH_STATUS_ACCOUNT_RE.search(line)
    return match.group(1) if match else None


def parse_gh_account_scopes(status_text: str) -> dict[str, set[str]]:
    """Parse ``gh auth status`` into ``{login: {scopes}}``."""
    accounts: dict[str, set[str]] = {}
    current: str | None = None
    for line in status_text.splitlines():
        matched = parse_gh_status_account(line)
        if matched is not None:
            current = matched
            accounts.setdefault(current, set())
        if current and "token scopes" in line.lower():
            accounts[current] |= set(re.findall(r"'([^']+)'", line))
    return accounts


def gh_account_failures(status_text: str) -> dict[str, str]:
    """``{login (casefolded): "failed" | "timeout"}`` for the accounts ``gh auth
    status`` couldn't verify: a failed login (an invalid or expired token) or a
    timeout reaching GitHub. Plain ``gh auth status`` exits nonzero for either."""
    out: dict[str, str] = {}
    for kind, login in _GH_STATUS_FAILURE_RE.findall(status_text):
        out[login.casefold()] = "timeout" if kind.lower().startswith("timeout") else "failed"
    return out


def _timeout_finding(login: str) -> str:
    return (f"couldn't verify gh account '{login}': gh auth status timed out reaching "
            "GitHub -- retry once GitHub is reachable")


def _live_codespaces_with_provenance() -> tuple[list[CodespaceInfo] | None, object | None]:
    """Return ``(live_codespaces, provenance)`` where provenance is non-None on real listings."""
    try:
        from . import lifecycle

        sink: list[lifecycle._ListProvenance] = []
        token = lifecycle._LAST_LIST_PROVENANCE.set(sink)
        try:
            rows = list(lifecycle.list_codespaces(concurrent=True))
        finally:
            lifecycle._LAST_LIST_PROVENANCE.reset(token)
        return rows, (sink[-1] if sink else None)
    except Exception:
        log.debug("could not list CodeSpaces; keeping every account binding", exc_info=True)
        return None, None


def _live_codespaces() -> list[CodespaceInfo] | None:
    """The CodeSpaces that still exist, or None when they can't be listed."""
    return _live_codespaces_with_provenance()[0]


_STALE_BINDING_FINDINGS: ContextVar[tuple[str, ...]] = ContextVar(
    "agent_codespaces_stale_binding_findings", default=(),
)
_KNOWN_GH_ACCOUNTS: ContextVar[frozenset[str] | None] = ContextVar(
    "agent_codespaces_known_gh_accounts", default=None,
)
_DOCTOR_SCOPE_CACHE: ContextVar[list[tuple[tuple[str, ...], bool]] | None] = ContextVar(
    "agent_codespaces_doctor_scope_cache", default=None,
)


@contextmanager
def doctor_scope_cache() -> Iterator[None]:
    """Share the classified CodeSpace account scope across doctor checks."""
    token = _DOCTOR_SCOPE_CACHE.set([])
    try:
        yield
    finally:
        _DOCTOR_SCOPE_CACHE.reset(token)


def codespace_scope_accounts(*, live_only: bool = False) -> tuple[tuple[str, ...], bool]:
    """``(explicit_accounts, uses_ambient)`` for CodeSpace operations.

    ``live_only`` judges against the CodeSpaces that exist now: it ignores
    bindings whose CodeSpace is gone (only ``delete_codespace`` unbinds, so one
    deleted elsewhere leaves its binding behind), and counts a live CodeSpace
    that is neither bound nor owned by a mapped account (an empty ``account``)
    as ambient ownership. When authenticated ``gh`` accounts are known (inside
    ``gh_auth_preflight``), unauthenticated bound-only accounts are excluded
    from login remedies and reported as repairable stale bindings.
    """
    accounts: list[str] = []
    uses_ambient = False
    bindings: list[AccountBinding] = []
    try:
        from . import account_binding

        bindings = account_binding.list_bindings()
    except Exception:
        log.debug("could not read CodeSpace account bindings", exc_info=True)
    repos: list[str] = []
    try:
        from .config import load_merged_config

        cfg = load_merged_config(include_cwd=False)
        repos = list(cfg.repos.keys())
    except Exception:
        log.debug("could not load CodeSpace repo config", exc_info=True)
    live, prov = _live_codespaces_with_provenance() if live_only else (None, None)
    live_by_name = {cs.name: cs for cs in live} if live is not None else None
    known_gh = _KNOWN_GH_ACCOUNTS.get()
    provider_accounts: set[str] = set()
    if known_gh is not None:
        try:
            from . import picker_auth

            provider_accounts = {
                login.casefold() for login in picker_auth.authorized_configs() if login
            }
        except Exception:
            pass
    listed_ok_accounts: set[str] = set()
    if prov is not None:
        listed_ok_accounts = set(getattr(prov, "live_by_account", {}).keys())
    elif live is not None:
        listed_ok_accounts = {
            cs.account.casefold() for cs in live if getattr(cs, "account", "")
        }
    inventory = None
    need_inventory = bool(repos) or (
        known_gh is not None and bool(bindings) and (
            live_by_name is None
            or prov is not None
            or any(b.codespace in live_by_name for b in bindings)
        )
    )
    if need_inventory:
        try:
            from . import gh_account

            # One routing snapshot serves every configured repo; a per-repo
            # lookup spawns agent-worktrees once per repo and dominates
            # readiness time.
            inventory = gh_account.account_inventory()
            for repo in repos:
                account = inventory.account_for(repo) if repo else None
                if account:
                    accounts.append(account)
                else:
                    uses_ambient = True
        except Exception:
            log.debug("could not resolve configured CodeSpace repo accounts", exc_info=True)
    configured_lower = {account.casefold() for account in accounts if account}
    prov_complete = getattr(prov, "complete_accounts", None) if prov is not None else None
    prov_live_by_acct = getattr(prov, "live_by_account", None) if prov is not None else None

    def _confirmed_deleted(binding: AccountBinding) -> bool:
        if live_by_name is None:
            return False
        if prov_complete is not None and prov_live_by_acct is not None:
            key = binding.account.casefold()
            return key in prov_complete and binding.codespace not in prov_live_by_acct.get(key, ())
        return binding.codespace not in live_by_name

    kept_bindings: list[AccountBinding] = []
    stale_findings: list[str] = []
    for binding in bindings:
        if not binding.account:
            continue
        acct_key = binding.account.casefold()
        authenticated_locally = (
            (known_gh is not None and acct_key in known_gh)
            or acct_key in provider_accounts
            or acct_key in listed_ok_accounts
        )
        if known_gh is not None and not authenticated_locally and acct_key not in configured_lower:
            mapped = (
                inventory.remapped_owner_target(binding.account)
                if inventory is not None else None
            )
            if isinstance(mapped, str) and mapped:
                stale_findings.append(
                    f"stale account binding for CodeSpace '{binding.codespace}': "
                    f"bound to '{binding.account}' (mapped to gh account '{mapped}') "
                    "-- run: agent-codespaces cleanup"
                )
                continue
            if _confirmed_deleted(binding):
                continue
            if live_by_name is not None and binding.codespace in live_by_name:
                live_acct = getattr(live_by_name[binding.codespace], "account", "") or ""
                if live_acct:
                    stale_findings.append(
                        f"stale account binding for CodeSpace '{binding.codespace}': "
                        f"bound to unauthenticated account '{binding.account}' "
                        f"(live owner: '{live_acct}') -- run: agent-codespaces cleanup"
                    )
                    continue
            stale_findings.append(
                f"stale account binding for CodeSpace '{binding.codespace}': "
                f"bound to unauthenticated account '{binding.account}' "
                "-- run: agent-codespaces cleanup"
            )
            continue
        if _confirmed_deleted(binding):
            continue
        kept_bindings.append(binding)
    if live is not None:
        bound = {b.codespace for b in kept_bindings}
        unbound = [cs for cs in live if cs.name not in bound]
        uses_ambient = uses_ambient or any(not getattr(cs, "account", "") for cs in unbound)
        accounts.extend(cs.account for cs in unbound if getattr(cs, "account", ""))
    _STALE_BINDING_FINDINGS.set(tuple(stale_findings))
    seen: list[str] = []
    for account in [*(b.account for b in kept_bindings if b.account), *accounts]:
        if account and account not in seen:
            seen.append(account)
    return tuple(seen), uses_ambient


def _active_scope_findings(
    lowered: dict[str, set[str]], combined: str, failures: dict[str, str] | None = None,
    account_login_remedy: Callable[[str], str] | None = None,
) -> list[str]:
    from . import gh_account

    active = gh_account.active_account()
    failure = (failures or {}).get(active.casefold()) if active else None
    if active and failure == "timeout":
        return [_timeout_finding(active)]
    if active and failure == "failed":
        remedy = account_login_remedy(active) if account_login_remedy else "run: gh auth login"
        return [f"active gh account '{active}' is not logged in -- {remedy}"]
    scopes = lowered.get(active.casefold()) if active else None
    if active and "codespace" not in {scope.casefold() for scope in (scopes or set())}:
        return [
            f"active gh account '{active}' is missing the 'codespace' scope "
            f"-- run: gh auth refresh -h github.com -u {active} -s codespace"
        ]
    if not active and "codespace" not in combined.lower():
        return [
            "gh token is missing the 'codespace' scope (needed for CodeSpace "
            "operations) -- run: gh auth refresh -h github.com -s codespace"
        ]
    return []


def gh_auth_preflight(
    status_func: Callable[[], tuple[int, str]],
    account_login_remedy: Callable[[str], str],
) -> list[str]:
    """Check gh auth and codespace scope only for CodeSpace-serving accounts."""
    msgs: list[str] = []
    rc, combined = status_func()
    if rc == -1:
        return ["gh CLI not found -- install from https://cli.github.com/ then run: gh auth login"]
    if rc == -2:
        return ["gh auth status timed out -- check your network / gh install."]
    per_account = parse_gh_account_scopes(combined)
    # A nonzero exit can come from any one stored account failing; only the
    # accounts selected below matter, so judge per account, not by exit code.
    if not per_account:
        return ["gh is not authenticated -- run: gh auth login"]
    failures = gh_account_failures(combined)
    lowered = {
        login.casefold(): scopes for login, scopes in per_account.items()
        if login.casefold() not in failures
    }
    known_gh = frozenset({login.casefold() for login in per_account} | set(failures))
    known_token = _KNOWN_GH_ACCOUNTS.set(known_gh)
    stale_token = _STALE_BINDING_FINDINGS.set(())
    try:
        accounts, uses_ambient = codespace_scope_accounts(live_only=True)
        stale_findings = list(_STALE_BINDING_FINDINGS.get())
    finally:
        _KNOWN_GH_ACCOUNTS.reset(known_token)
        _STALE_BINDING_FINDINGS.reset(stale_token)
    scope_cache = _DOCTOR_SCOPE_CACHE.get()
    if scope_cache is not None:
        scope_cache.append((accounts, uses_ambient))
    if not accounts:
        msgs.extend(_active_scope_findings(lowered, combined, failures, account_login_remedy))
        msgs.extend(stale_findings)
        return msgs
    if uses_ambient:
        msgs.extend(_active_scope_findings(lowered, combined, failures, account_login_remedy))
    provider_accounts: set[str] = set()
    try:
        from . import picker_auth

        provider_accounts = {
            login.casefold() for login in picker_auth.authorized_configs() if login
        }
    except Exception:
        pass
    for login in accounts:
        scopes = lowered.get(login.casefold())
        if failures.get(login.casefold()) == "timeout":
            msgs.append(_timeout_finding(login))
        elif scopes is None:
            if login.casefold() in provider_accounts:
                continue
            msgs.append(f"CodeSpace gh account '{login}' is not logged in -- {account_login_remedy(login)}")
        elif "codespace" not in {scope.casefold() for scope in scopes}:
            msgs.append(
                f"CodeSpace gh account '{login}' is missing the 'codespace' scope "
                f"-- run: gh auth refresh -h github.com -u {login} -s codespace"
            )
    msgs.extend(stale_findings)
    return msgs


def host_from_url(url: str) -> str | None:
    """Extract the host from a git remote URL.

    Handles ``https://host/path``, ``ssh://git@host/path`` and the scp-like
    ``git@host:path`` form. Returns ``None`` for unparseable / local paths.
    """
    url = url.strip()
    if not url:
        return None

    # scp-like syntax: [user@]host:path (no scheme, has ':' before any '/')
    if "://" not in url:
        if "@" in url:
            url = url.split("@", 1)[1]
        if ":" in url:
            host = url.split(":", 1)[0]
            return host or None
        return None

    hostname = urlsplit(url).hostname
    return hostname or None


def parse_remote_hosts(remote_output: str) -> list[str]:
    """Parse unique remote hosts from ``git remote -v`` output.

    Output lines look like ``origin\\thttps://host/org/repo (fetch)``.
    Returns hosts in first-seen order, de-duplicated.
    """
    hosts: list[str] = []
    for line in remote_output.splitlines():
        fields = line.split()
        if len(fields) < 2:
            continue
        host = host_from_url(fields[1])
        if host and host not in hosts:
            hosts.append(host)
    return hosts


async def host_has_auth(
    host: str,
    *,
    source: GitCredentialSource | None = None,
    timeout: float = 15.0,
) -> bool:
    """Whether the host has resolvable local auth for ``host``.

    Probes the local credential store the same way the relay does. With the
    non-interactive env baked into :class:`GitCredentialSource`, a missing
    credential fails fast (no prompt) rather than hanging.
    """
    src = source or GitCredentialSource()
    try:
        response = await src.resolve(
            "get", {"protocol": "https", "host": host}, timeout=timeout,
        )
    except Exception:
        log.debug("Auth probe for %s raised", host, exc_info=True)
        return False
    return bool(response and "password=" in response)


@dataclass(frozen=True)
class GithubCredentialPreflight:
    """Host-side github.com relay credential readiness."""

    ok: bool
    reason_code: str | None = None
    detail: str = ""
    remedy: str = ""
    source: str | None = None
    account: str | None = None
    context: str | None = None

    def to_dict(self) -> dict[str, str | bool | None]:
        return {
            "ok": self.ok,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "remedy": self.remedy,
            "source": self.source,
            "account": self.account,
            "context": self.context,
        }


def github_credential_remedy(account: str | None, *, ambiguous: bool = False) -> str:
    if ambiguous:
        return (
            "bind the CodeSpace to its GitHub account by running the CodeSpace "
            "operation under the intended account; the relay will pass that "
            "account as the GCM username. Optional interim only: "
            "`git config --global credential.https://github.com.username <account>`."
        )
    user = f" --username {account}" if account else ""
    return (
        f"sign in to GitHub in Git Credential Manager: "
        f"`git credential-manager github login{user}`. Optional interim only: "
        "`git config --global credential.https://github.com.username <account>`."
    )


def gcm_github_accounts(*, timeout: float = 10.0) -> list[str]:
    """Best-effort list of Git Credential Manager github.com accounts."""
    try:
        result = subprocess.run(
            ["git", "credential-manager", "github", "list"],
            creationflags=no_window_flags(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []
    accounts: list[str] = []
    for line in (result.stdout or "").splitlines():
        for token in line.replace(",", " ").split():
            if token and token not in {"x-access-token", "github.com"}:
                accounts.append(token)
                break
    unique: list[str] = []
    for account in accounts:
        if account not in unique:
            unique.append(account)
    return unique


async def github_credential_preflight(
    account: str | None = None,
    *,
    git_source: GitCredentialSource | None = None,
    gcm_accounts: list[str] | None = None,
    relay_port: int | None = None,
    timeout: float = 15.0,
) -> GithubCredentialPreflight:
    """Verify the relay can produce a github.com git credential on the host.

    When a live Bridge credential relay is listening (and no custom
    ``git_source`` is supplied), validates the actual serving relay over
    loopback (``context="serving-relay"``) so preflight catches CWD, runtime,
    or identity discrepancies before CodeSpace plugin installation. Otherwise
    probes ``GitCredentialSource`` in a neutral non-repository directory
    (``context="neutral-host"``).
    """
    import asyncio
    import time

    deadline = time.monotonic() + timeout
    login = (account or "").strip() or None

    if git_source is None and relay_port != 0:
        port = relay_port if relay_port is not None else _discover_serving_relay_port()
        if port is not None and port > 0:
            probe = await _probe_serving_relay_github_credential(
                port,
                login,
                base_remedy=github_credential_remedy(login),
                timeout=max(0.1, deadline - time.monotonic()),
            )
            if probe.reachable:
                if probe.ok:
                    return GithubCredentialPreflight(
                        ok=True,
                        source="serving-relay",
                        account=login,
                        context="serving-relay",
                    )
                if not login and not probe.identity_mismatch and not probe.missing_capability:
                    remaining = deadline - time.monotonic()
                    accounts = gcm_accounts if gcm_accounts is not None else (
                        gcm_github_accounts(timeout=remaining) if remaining > 0.5 else []
                    )
                    if len(accounts) > 1:
                        return GithubCredentialPreflight(
                            ok=False,
                            reason_code=GITHUB_CREDENTIAL_AMBIGUOUS,
                            detail=(
                                "github.com has multiple host GCM accounts and this CodeSpace "
                                "has no bound account to pass as username"
                            ),
                            remedy=github_credential_remedy(None, ambiguous=True),
                            source="serving-relay",
                            context="serving-relay",
                        )
                return GithubCredentialPreflight(
                    ok=False,
                    reason_code=GITHUB_CREDENTIAL_UNAVAILABLE,
                    detail=probe.detail,
                    remedy=probe.remedy,
                    source="serving-relay",
                    account=login,
                    context="serving-relay",
                )

    context = "custom-source" if git_source is not None else "neutral-host"
    fields = {"protocol": "https", "host": "github.com"}
    if login:
        fields["username"] = login

    sources = [git_source or GitCredentialSource(github_username=login)]
    identity_mismatch_user: str | None = None
    for source in sources:
        try:
            # Bounded and cancellable: a hung helper is killed at the deadline
            # (the relay's own resolve allows itself longer).
            response = await asyncio.wait_for(
                source.resolve("get", dict(fields), timeout=timeout),
                timeout=max(0.1, deadline - time.monotonic()),
            )
        except Exception:
            log.debug(
                "github.com credential preflight source %s raised",
                getattr(source, "name", type(source).__name__),
                exc_info=True,
            )
            response = None
        if response:
            kv = _parse_relay_kv(response)
            has_password = bool(kv.get("password"))
            has_quit = kv.get("quit") == "1"
            returned_user = kv.get("username", "").strip()
            del kv
            if has_password and not has_quit:
                if _username_matches_bound_account(returned_user, login):
                    return GithubCredentialPreflight(
                        ok=True,
                        source=getattr(source, "name", type(source).__name__),
                        account=login,
                        context=context,
                    )
                identity_mismatch_user = returned_user

    if identity_mismatch_user is not None and login:
        return GithubCredentialPreflight(
            ok=False,
            reason_code=GITHUB_CREDENTIAL_UNAVAILABLE,
            detail=(
                f"the host credential check ({context}) returned a github.com "
                f"credential for '{identity_mismatch_user}' instead of bound "
                f"account '{login}'"
            ),
            remedy=github_credential_remedy(login),
            account=login,
            context=context,
        )

    remaining = deadline - time.monotonic()
    accounts = gcm_accounts if gcm_accounts is not None else (
        gcm_github_accounts(timeout=remaining) if remaining > 0.5 else []
    )
    if not login and len(accounts) > 1:
        return GithubCredentialPreflight(
            ok=False,
            reason_code=GITHUB_CREDENTIAL_AMBIGUOUS,
            detail=(
                "github.com has multiple host GCM accounts and this CodeSpace "
                "has no bound account to pass as username"
            ),
            remedy=github_credential_remedy(None, ambiguous=True),
            context=context,
        )

    return GithubCredentialPreflight(
        ok=False,
        reason_code=GITHUB_CREDENTIAL_UNAVAILABLE,
        detail=(
            f"the host relay preflight ({context}) could not produce a non-interactive "
            f"github.com credential for {login}" if login
            else f"the host relay preflight ({context}) could not produce a non-interactive "
            "github.com credential from Git Credential Manager"
        ),
        remedy=github_credential_remedy(login),
        account=login,
        context=context,
    )


def run_github_credential_preflight(account: str | None = None) -> GithubCredentialPreflight:
    import asyncio

    return asyncio.run(github_credential_preflight(account))


def run_github_credential_doctor_checks() -> list[GithubCredentialPreflight]:
    """One relay credential preflight per CodeSpace-serving account.

    Accounts bound to a still-existing CodeSpace, and configured repo accounts,
    are each checked; the active account is added only when some CodeSpace
    operation still uses ambient ownership (or when nothing is bound at all).
    """
    from . import gh_account

    scope_cache = _DOCTOR_SCOPE_CACHE.get()
    if scope_cache:
        accounts, uses_ambient = scope_cache[-1]
    else:
        accounts, uses_ambient = codespace_scope_accounts(live_only=True)
    targets: list[str | None] = list(accounts)
    if uses_ambient or not targets:
        active = gh_account.active_account()
        if active not in targets:
            targets.append(active)
    return [run_github_credential_preflight(account) for account in targets]


def emit_github_credential_doctor(result: GithubCredentialPreflight) -> None:
    if result.ok:
        who = f" for '{result.account}'" if result.account else ""
        ctx = f" via {result.context}" if result.context else ""
        print(f"[OK] github.com credential relay preflight can produce a credential{who}{ctx}.")
        return
    ctx = f" ({result.context})" if result.context else ""
    print(f"[github-credential] relay credential issue{ctx}:", file=sys.stderr)
    print(
        f"  - {result.reason_code}: {result.detail}\n"
        f"    Remedy: {result.remedy}",
        file=sys.stderr,
    )


async def verify_remote_auth(
    run_remote: Callable[[str], Awaitable[str]],
    *,
    source: GitCredentialSource | None = None,
    timeout: float = 15.0,
    extra_hosts: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Verify host auth for every domain the session's git remotes use.

    Probes the union of: the **workspace/product** checkout's remotes, the
    **dotfiles** checkout's remotes (both via ``REMOTE_LIST_COMMAND``), and any
    ``extra_hosts`` the caller guarantees (e.g. the configured dotfiles repo's
    host, so github.com is verified even before the dotfiles clone exists).

    ``run_remote`` runs a shell command on the CodeSpace and returns its stdout
    (used to fetch ``git remote -v``). Returns ``(hosts, missing)`` where
    ``hosts`` is every distinct domain checked and ``missing`` is the subset
    with no resolvable local auth. An empty ``hosts`` list means nothing to
    verify (a no-op). A failure listing remotes does not suppress ``extra_hosts``.
    """
    try:
        remote_output = await run_remote(REMOTE_LIST_COMMAND)
    except Exception:
        log.debug("Could not list remote git remotes", exc_info=True)
        remote_output = ""

    hosts = parse_remote_hosts(remote_output or "")
    for host in extra_hosts or []:
        if host and host not in hosts:
            hosts.append(host)
    if not hosts:
        return [], []

    src = source or GitCredentialSource()
    missing: list[str] = []
    for host in hosts:
        if not await host_has_auth(host, source=src, timeout=timeout):
            missing.append(host)
    return hosts, missing


# The well-known Azure DevOps resource (app) ID. A REST bearer for Azure DevOps
# is an AAD token for this resource's default scope; the relay mints it via the
# host az identity (get-azure-token). See #77.
ADO_REST_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"


class AdoRestAuthError(RuntimeError):
    """The host cannot mint an ADO REST bearer and enforcement is enabled (#77).

    Raised by the connect-time preflight so the caller can abort the connect
    cleanly (a clear message + non-zero exit) instead of proceeding into a
    silent, later ADO-REST failure mid-dispatch.
    """


def _ado_scope(resource: str = ADO_REST_RESOURCE) -> str:
    """The v2 default scope for an ADO/AAD resource (``<resource>/.default``)."""
    r = (resource or ADO_REST_RESOURCE).strip().rstrip("/")
    return r if r.endswith("/.default") else r + "/.default"


async def host_can_mint_ado_token(
    resource: str = ADO_REST_RESOURCE, *, timeout: float = 30.0,
) -> bool:
    """Whether the *host* can mint an ADO REST bearer for ``resource``.

    Exercises the same routing the relay uses: an injected test bearer
    (``InjectedTokenSource``) is honored first when present, then the host az
    identity (``AzLoginSource`` + ``get-azure-token`` with scope normalization).
    A True result means a dispatched agent's ``ado-auth-helper get-access-token``
    will succeed over the relay. Never raises; a probe failure returns False.
    """
    scope = _ado_scope(resource)
    # Mirror the relay's source order: a pre-minted injected bearer (a hermetic
    # test venue that cannot run `az login`) satisfies the gate exactly as it
    # serves the runtime request. Inert when its env var is unset (returns None).
    try:
        from credential_relay.sources.injected_token import InjectedTokenSource

        inj = InjectedTokenSource(allowed_resources=["*"])
        resp = await inj.resolve(
            "get-azure-token", {"scope": scope}, timeout=timeout,
        )
        if resp and "token=" in resp:
            return True
    except Exception:
        log.debug("injected ADO REST token probe raised", exc_info=True)
    try:
        from credential_relay.sources.az_login import AzLoginSource

        src = AzLoginSource(allowed_resources=["*"], cache_ttl_override=0)
        resp = await src.resolve(
            "get-azure-token", {"scope": scope}, timeout=timeout,
        )
    except Exception:
        log.debug("ADO REST token probe raised", exc_info=True)
        return False
    return bool(resp and "token=" in resp)


async def enforce_host_ado_login(
    resource: str = ADO_REST_RESOURCE, *, timeout: float = 300.0,
) -> bool:
    """Run ``az login --scope <resource>/.default`` on the host to enforce login.

    Interactive: opens the host's browser for the human at the machine. Bounded
    by ``timeout`` so a connect never blocks indefinitely. Returns True if login
    completed AND the host can subsequently mint the ADO REST token. Never
    raises.
    """
    import asyncio
    import shutil

    az = shutil.which("az")
    if not az:
        log.error("#77 enforce login: az CLI not found on PATH -- cannot sign in")
        return False
    scope = _ado_scope(resource)
    argv = (["cmd", "/c", az] if az.lower().endswith((".cmd", ".bat")) else [az])
    argv += ["login", "--scope", scope, "--only-show-errors"]
    log.warning(
        "#77: host cannot mint an ADO REST bearer -- launching `az login "
        "--scope %s` on the host to enforce sign-in (complete it in the "
        "browser).", scope,
    )
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (TimeoutError, asyncio.TimeoutError):
        log.error("#77 enforce login: `az login` timed out after %.0fs", timeout)
        return False
    except Exception:
        log.error("#77 enforce login: `az login` failed to run", exc_info=True)
        return False
    if proc.returncode != 0:
        log.error(
            "#77 enforce login: `az login --scope %s` failed (exit %d): %s",
            scope, proc.returncode, stderr.decode(errors="replace").strip(),
        )
        return False
    # Confirm the identity can now actually mint the token.
    return await host_can_mint_ado_token(resource)
