"""Persisted CodeSpace -> owning gh account bindings.

Resolvers normally discover the owning gh account by merging
``gh codespace list`` across mapped accounts. This non-TTL store records the
account at creation/adoption time so per-name operations can remain pinned to
the owning account even if the ambient ``gh`` account changes later.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from typing import Any

from .config import RUNTIME_DIR, ensure_runtime_dir

log = logging.getLogger("agent-codespaces")

BINDINGS_FILE = RUNTIME_DIR / "account-bindings.json"
_LOCK_FILE = RUNTIME_DIR / "account-bindings.lock"


@dataclass
class AccountBinding:
    """The owning gh account for one CodeSpace."""

    codespace: str
    account: str
    bound_at: float
    repo: str = ""


@contextmanager
def _binding_lock(
    timeout: float = 10.0, poll: float = 0.05, *, stale_after: float | None = None,
) -> Iterator[None]:
    """Cross-platform exclusive lock via O_CREAT|O_EXCL lock file.

    Mirrors ``status._status_lock`` (including stale-lock recovery) so the
    non-TTL stores behave identically under contention. ``stale_after``
    (default ``3 * timeout``) is how old a lock must be to be recovered, so a
    caller with a short deadline never steals a live holder's lock.
    """
    ensure_runtime_dir()
    deadline = time.monotonic() + timeout
    stale = stale_after if stale_after is not None else timeout * 3
    fd = None
    while True:
        try:
            fd = os.open(str(_LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            if time.monotonic() >= deadline:
                try:
                    age = time.time() - _LOCK_FILE.stat().st_mtime
                    if age > stale:
                        _LOCK_FILE.unlink(missing_ok=True)
                        continue
                except OSError:
                    pass
                raise RuntimeError(
                    "Could not acquire account binding lock (held by another process)"
                ) from None
            time.sleep(poll)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        _LOCK_FILE.unlink(missing_ok=True)


def _read(*, strict: bool = False) -> dict[str, AccountBinding]:
    """Read bindings; legacy calls return {} for absent or corrupt state.

    Unknown keys remain forward-compatible. Strict admission reads distinguish
    absent state from corruption or read failure; legacy readers stay tolerant.
    """
    try:
        raw = json.loads(BINDINGS_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        if strict:
            raise RuntimeError("Account binding store is unreadable or corrupt") from exc
        if not isinstance(exc, (OSError, json.JSONDecodeError)):
            raise
        log.warning("account-bindings.json unreadable; treating as empty")
        return {}
    if strict and not isinstance(raw, dict):
        raise RuntimeError("Malformed account binding store")
    known = {"codespace", "account", "bound_at", "repo"}
    out: dict[str, AccountBinding] = {}
    for name, rec in (raw or {}).items():
        if not isinstance(rec, dict):
            if strict:
                raise RuntimeError("Malformed account binding record")
            continue
        fields = {k: v for k, v in rec.items() if k in known}
        fields.setdefault("codespace", name)
        try:
            record = AccountBinding(**fields)
            if strict and (
                not name or record.codespace != name
                or not isinstance(record.account, str) or not record.account
                or not isinstance(record.repo, str)
                or type(record.bound_at) not in (int, float)
            ):
                raise ValueError("Invalid binding fields")
            out[name] = record
        except (TypeError, ValueError) as exc:
            if strict:
                raise RuntimeError("Malformed account binding record") from exc
            continue
    return out


def _write(records: dict[str, AccountBinding]) -> None:
    """Atomically write the binding file."""
    _write_payload({name: asdict(rec) for name, rec in records.items()})


def _write_payload(payload: dict[str, Any]) -> None:
    ensure_runtime_dir()
    tmp = BINDINGS_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.replace(tmp, BINDINGS_FILE)


def bind(
    codespace: str, account: str, repo: str = "", *, strict: bool = False,
) -> AccountBinding | None:
    """Persist the owning gh ``account`` for ``codespace``."""
    if not codespace or not account:
        return None
    with _binding_lock():
        records = _read(strict=strict)
        rec = AccountBinding(
            codespace=codespace,
            account=account,
            repo=repo,
            bound_at=time.time(),
        )
        records[codespace] = rec
        if strict:
            try:
                try:
                    payload = json.loads(BINDINGS_FILE.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    payload = {}
                if not isinstance(payload, dict) or not isinstance(payload.get(codespace, {}), dict):
                    raise ValueError("Malformed account binding document")
                payload[codespace] = {**payload.get(codespace, {}), **asdict(rec)}
                _write_payload(payload)
            except (OSError, ValueError, TypeError) as error:
                raise RuntimeError("Account binding update was not confirmed") from error
        else:
            _write(records)
        log.info("CodeSpace %s bound to gh account %s", codespace, account)
        return rec


def bound_account(codespace: str) -> str | None:
    """Return the bound gh account for ``codespace``, or None."""
    try:
        with _binding_lock():
            rec = _read().get(codespace)
        return (rec.account or None) if rec else None
    except Exception:
        return None


def bound_repo(codespace: str) -> str | None:
    """Return the ``owner/repo`` recorded with ``codespace``'s binding, or None."""
    try:
        with _binding_lock():
            rec = _read().get(codespace)
        return (rec.repo or None) if rec else None
    except Exception:
        return None


def bound_account_or_raise(codespace: str, *, timeout: float = 10.0) -> str | None:
    """Like :func:`bound_account`, but propagates a lock-acquisition
    failure instead of silently degrading to "no binding" -- for a
    caller (e.g. a destructive CodeSpace reclaim) that must not treat an
    UNAVAILABLE authoritative binding the same as a confirmed absence of
    one (claim-provider-pattern effort review finding: "Fail closed when
    account binding cannot be read"). A missing/corrupt bindings FILE
    still degrades to "no binding" here too -- that is this store's own
    intentional, documented contract (see :func:`_read`'s own docstring)
    -- only lock CONTENTION (a transient, ambiguous unavailability, not a
    confirmed empty store) propagates. ``timeout`` bounds the lock wait."""
    with _binding_lock(timeout=timeout, stale_after=30.0):
        rec = _read().get(codespace)
    return (rec.account or None) if rec else None


def unbind(codespace: str) -> bool:
    """Remove a CodeSpace account binding. Returns True if removed."""
    with _binding_lock():
        records = _read()
        if codespace not in records:
            return False
        del records[codespace]
        _write(records)
        log.info("CodeSpace %s account binding cleared", codespace)
        return True


def list_bindings(*, strict: bool = False) -> list[AccountBinding]:
    """Return bindings; opt-in strict admission refuses damaged or unreadable state."""
    try:
        with _binding_lock():
            return list(_read(strict=strict).values())
    except OSError as exc:
        if strict:
            raise RuntimeError("Account binding store is unavailable") from exc
        raise


def classify_cleanup_failures(
    failed_accounts: Mapping[str, str],
    *,
    candidate_bindings: Iterable[AccountBinding] = (),
    complete_accounts: frozenset[str] = frozenset(),
) -> tuple[frozenset[str], dict[str, str]]:
    """Split listing failures and excluded bindings into confirmed-stale vs real failures."""
    candidates_list = [b for b in candidate_bindings if b.account and b.account.casefold() not in complete_accounts]
    if not failed_accounts and not candidates_list:
        return frozenset(), {}
    from ._peer_launch import ContextRefused
    from . import gh_account

    protected_lower: set[str] = set()
    try:
        from .config import load_merged_config

        inv = gh_account.account_inventory()
        protected_lower.update(a.casefold() for a in inv.accounts if a)
        if inv.default_account:
            protected_lower.add(inv.default_account.casefold())
        cfg = load_merged_config(include_cwd=False)
        for repo in cfg.repos:
            resolved = inv.account_for(repo)
            if resolved:
                protected_lower.add(resolved.casefold())
    except ContextRefused:
        raise
    except Exception:
        # Routing or config unavailable: cannot prove any failed or excluded account is stale.
        return frozenset(), dict(failed_accounts)
    active = gh_account.active_account()
    if active:
        protected_lower.add(active.casefold())
    stale_set: set[str] = {
        acct for acct, err in failed_accounts.items()
        if acct and acct not in protected_lower
        and "credential" in err.lower() and "unavailable" in err.lower()
        and gh_account.is_account_confirmed_unauthenticated(acct)
    }
    checked: set[str] = set(stale_set)
    for binding in candidates_list:
        acct = binding.account.casefold()
        if acct in checked or acct in protected_lower or acct in failed_accounts:
            continue
        checked.add(acct)
        if inv.is_remapped_owner(binding.account) and gh_account.is_account_confirmed_unauthenticated(binding.account):
            stale_set.add(acct)
    unauth_stale = frozenset(stale_set)
    non_stale = {
        acct: err for acct, err in failed_accounts.items()
        if acct not in unauth_stale
    }
    return unauth_stale, non_stale


def prune_stale_bindings(
    live_accounts_by_codespace: Mapping[str, frozenset[str] | set[str]],
    *,
    complete_accounts: frozenset[str] = frozenset(),
    unauthenticated_stale_accounts: frozenset[str] = frozenset(),
    expected_records: Mapping[str, AccountBinding] | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Remove persisted bindings proven absent or unauthenticated-stale.

    ``live_accounts_by_codespace`` maps casefolded account login (``""`` for
    ambient) to the set of live CodeSpace names observed under *that* account.
    A binding is pruned only when:
    - its own account is in ``complete_accounts`` (a successful, non-truncated
      listing for that exact account) and its CodeSpace is absent from that
      account's live set; OR
    - its account is in ``unauthenticated_stale_accounts`` (proven to have no
      usable credential and not a mapped/configured login).

    When ``expected_records`` is provided (snapshotted before network listing),
    only records unchanged since the snapshot are removed so concurrent binds
    created or updated during listing are never deleted.
    """
    removed: list[str] = []
    with _binding_lock():
        records = _read()
        stale_names: list[str] = []
        for name, rec in records.items():
            if expected_records is not None and expected_records.get(name) != rec:
                continue
            acct_key = rec.account.casefold()
            if acct_key in unauthenticated_stale_accounts:
                stale_names.append(name)
            elif acct_key in complete_accounts:
                if name not in live_accounts_by_codespace.get(acct_key, ()):
                    stale_names.append(name)
        for name in stale_names:
            rec = records[name]
            removed.append(f"{name} ({rec.account})")
            if not dry_run:
                del records[name]
        if stale_names and not dry_run:
            _write(records)
            log.info("Pruned %d stale CodeSpace account binding(s)", len(stale_names))
    return removed


def prune_bindings_from_listing(
    live: list[Any],
    *,
    live_by_account: Mapping[str, frozenset[str] | set[str]] | None,
    complete_accounts: frozenset[str] | None,
    unauthenticated_stale_accounts: frozenset[str],
    expected_records: Mapping[str, AccountBinding],
    dry_run: bool = False,
) -> list[str]:
    """Prune stale bindings from either full provenance or a mocked live list."""
    if live_by_account is not None and complete_accounts is not None:
        live_map: Mapping[str, frozenset[str] | set[str]] = live_by_account
        complete_accts = complete_accounts
    else:
        grouped: dict[str, set[str]] = {}
        for cs in live:
            grouped.setdefault((getattr(cs, "account", "") or "").casefold(), set()).add(cs.name)
        live_map = grouped
        complete_accts = (
            frozenset(grouped)
            | frozenset(b.account.casefold() for b in expected_records.values() if b.account)
            if len(live) < 50 else frozenset()
        )
    return prune_stale_bindings(
        live_map,
        complete_accounts=complete_accts,
        unauthenticated_stale_accounts=unauthenticated_stale_accounts,
        expected_records=expected_records,
        dry_run=dry_run,
    )


def capture_complete_live_names(list_fn: Callable[[], list[Any]]) -> set[str] | None:
    """Return live CodeSpace names only when every listed account succeeded completely."""
    from . import lifecycle

    sink: list[lifecycle._ListProvenance] = []
    token = lifecycle._LAST_LIST_PROVENANCE.set(sink)
    try:
        rows = list_fn()
    except RuntimeError:
        return None
    finally:
        lifecycle._LAST_LIST_PROVENANCE.reset(token)
    prov = sink[-1] if sink else None
    if prov is not None and (prov.failed_accounts or prov.truncated_accounts):
        return None
    return {cs.name for cs in rows}


def bound_accounts() -> tuple[str, ...]:
    """Return distinct non-empty bound gh logins."""
    try:
        return bound_accounts_or_raise()
    except Exception:
        return ()


def bound_accounts_or_raise() -> tuple[str, ...]:
    """Like :func:`bound_accounts`, but propagates a lock-acquisition
    failure instead of silently degrading to an empty tuple -- for a
    caller (e.g. building the fallback candidate list for a destructive
    CodeSpace reclaim) that must not treat an UNAVAILABLE binding store
    the same as a confirmed empty one (claim-provider-pattern effort
    review finding: "Propagate binding read failures instead of scanning
    accounts"). Losing visibility into which accounts hold bindings and
    then still scanning mapped/ambient accounts anyway risks selecting
    (and reclaiming!) a same-named CodeSpace under the wrong account."""
    seen: list[str] = []
    with _binding_lock():
        records = _read()
    for rec in records.values():
        if rec.account and rec.account not in seen:
            seen.append(rec.account)
    return tuple(seen)
