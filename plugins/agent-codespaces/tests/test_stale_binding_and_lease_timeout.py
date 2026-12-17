"""Tests for stale account-binding isolation/cleanup and lease-list timeout reporting."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from dropin_registry import ScanAuthority, ScanSnapshot

from agent_codespaces import (
    __main__ as cli,
    account_binding,
    account_candidates,
    allocation,
    auth_preflight,
    config as config_mod,
    coordination,
    gh_account,
    lifecycle,
    picker_auth,
    reuse,
    worktrees,
)
from agent_codespaces._peer_launch import ContextRefused

_REAL_LIST_LEASES = coordination.list_leases

_GH_STATUS_ALICE = """github.com
  x Logged in to github.com account alice (keyring)
  - Active account: true
  - Token scopes: 'codespace', 'gist', 'read:org', 'repo'
"""

_GH_STATUS_ALICE_AND_BOB = _GH_STATUS_ALICE + """
  x Logged in to github.com account bob (keyring)
  - Active account: false
  - Token scopes: 'codespace', 'gist', 'repo'
"""


def _redirect_binding_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(account_binding, "BINDINGS_FILE", tmp_path / "account-bindings.json")
    monkeypatch.setattr(account_binding, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(account_binding, "_LOCK_FILE", tmp_path / "account-bindings.lock")
    monkeypatch.setattr(account_binding, "ensure_runtime_dir", lambda: None)


def _clean_provider_reports() -> config_mod.ConfigProviderReports:
    return config_mod.ConfigProviderReports(
        active_plugins=config_mod.ConfigDropinRegistryReport(
            snapshot=ScanSnapshot(registry="plugin-manifests", authority=ScanAuthority.COMPLETE),
            active_entries={},
        ),
        config_d=config_mod.ConfigDropinRegistryReport(
            snapshot=ScanSnapshot(registry="config.d", authority=ScanAuthority.COMPLETE),
            active_entries={},
        ),
    )


def test_account_inventory_identifies_remapped_org_owner() -> None:
    inventory = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice", "alice": "alice"},
    )
    assert inventory.remapped_owner_target("contoso-org") == "alice"
    assert inventory.is_remapped_owner("CONTOSO-ORG") is True
    assert inventory.is_remapped_owner("alice") is False
    assert inventory.is_remapped_owner("unmapped") is False


@pytest.mark.parametrize("concurrent", [False, True])
def test_list_codespaces_returns_empty_when_valid_account_succeeds_and_stale_fails(
    monkeypatch: pytest.MonkeyPatch, concurrent: bool,
) -> None:
    def fake_candidates(
        *, on_account: Callable[[str | None], None] | None = None, concurrent: bool = False,
    ) -> tuple[str | None, ...]:
        for login in ("alice", "stale-org"):
            if on_account is not None:
                on_account(login)
        return ("alice", "stale-org")

    monkeypatch.setattr(account_candidates, "candidates", fake_candidates)

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "stale-org":
            raise RuntimeError(
                "Selected CodeSpace credential for 'stale-org' is unavailable; no ambient fallback."
            )
        return []

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    assert lifecycle.list_codespaces(concurrent=concurrent) == []


@pytest.mark.parametrize("concurrent", [False, True])
def test_list_codespaces_still_raises_when_all_candidates_fail(
    monkeypatch: pytest.MonkeyPatch, concurrent: bool,
) -> None:
    def fake_candidates(
        *, on_account: Callable[[str | None], None] | None = None, concurrent: bool = False,
    ) -> tuple[str | None, ...]:
        if on_account is not None:
            on_account("alice")
        return ("alice",)

    monkeypatch.setattr(account_candidates, "candidates", fake_candidates)

    def fail_under(_login: str | None) -> list[lifecycle.CodespaceInfo]:
        raise RuntimeError("gh codespace list failed: network down")

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fail_under)
    with pytest.raises(RuntimeError, match="network down"):
        lifecycle.list_codespaces(concurrent=concurrent)


def test_get_codespace_status_skips_unauthenticated_remapped_org_and_keeps_authenticated_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice", "bob": "alice"},
    )
    inv_calls = {"n": 0}

    def read_inventory() -> gh_account.AccountInventory:
        inv_calls["n"] += 1
        return routing

    monkeypatch.setattr(gh_account, "account_inventory", read_inventory)
    monkeypatch.setattr(
        gh_account, "is_account_confirmed_unauthenticated",
        lambda acct: acct == "contoso-org",
    )
    monkeypatch.setattr(account_binding, "bound_account_or_raise", lambda _name: None)
    monkeypatch.setattr(
        account_binding, "bound_accounts_or_raise", lambda: ("contoso-org", "bob"),
    )

    probed: list[str | None] = []

    def fake_status(
        _name: str, account: str | None, **_kw: object,
    ) -> tuple[bool, str | None]:
        probed.append(account)
        if account == "contoso-org":
            raise RuntimeError(
                "could not mint an authenticated gh token for account contoso-org "
                "-- refusing to fall back to ambient auth for this strict lookup"
            )
        if account == "bob":
            return True, "Available"
        return False, None

    monkeypatch.setattr(lifecycle, "_get_codespace_status_under", fake_status)
    exists, state, resolved = lifecycle.get_codespace_status_with_account("cs-bob")
    assert (exists, state, resolved) == (True, "Available", "bob")
    assert probed == ["alice", "contoso-org", "bob"]
    assert inv_calls["n"] == 1


def test_gh_auth_preflight_keeps_authenticated_binding_even_if_owner_is_remapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"bob": "alice"},
    )
    live_cs = lifecycle.CodespaceInfo(
        name="cs-shared-name", display_name="dup", repository="bob/repo",
        branch="main", state="Available", machine="large", account="alice",
    )
    bindings = [
        account_binding.AccountBinding(
            codespace="cs-shared-name", account="bob", bound_at=1.0, repo="bob/repo",
        ),
    ]
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(lifecycle, "list_codespaces", lambda **_kw: [live_cs])

    msgs = auth_preflight.gh_auth_preflight(
        lambda: (0, _GH_STATUS_ALICE_AND_BOB),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert msgs == []


def test_gh_auth_preflight_reports_remapped_org_binding_without_asking_to_login_as_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
        repositories={"contoso-org/app": "alice"},
    )
    bindings = [
        account_binding.AccountBinding(
            codespace="cs-stale", account="contoso-org", bound_at=1.0, repo="contoso-org/app",
        ),
    ]
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config",
        lambda **_kw: SimpleNamespace(repos={"contoso-org/app": object()}),
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(lifecycle, "list_codespaces", lambda **_kw: [])

    msgs = auth_preflight.gh_auth_preflight(
        lambda: (0, _GH_STATUS_ALICE),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert len(msgs) == 1
    assert "stale account binding" in msgs[0]
    assert "cs-stale" in msgs[0]
    assert "agent-codespaces cleanup" in msgs[0]
    assert "gh auth login" not in msgs[0]


def test_doctor_shares_classified_scope_offline_so_gcm_skips_stale_binding(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    bindings = [
        account_binding.AccountBinding(
            codespace="cs-offline", account="unmapped-org", bound_at=1.0, repo="unmapped-org/app",
        ),
    ]
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: gh_account.AccountInventory())
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")
    monkeypatch.setattr(
        lifecycle, "list_codespaces",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(cli, "_gh_auth_status", lambda **_kw: (0, _GH_STATUS_ALICE))
    monkeypatch.setattr(cli, "scan_config_providers", _clean_provider_reports)

    gcm_checked: list[str | None] = []

    def fake_gcm(account: str | None = None) -> auth_preflight.GithubCredentialPreflight:
        gcm_checked.append(account)
        return auth_preflight.GithubCredentialPreflight(ok=True, source="git-credential", account=account)

    monkeypatch.setattr(auth_preflight, "run_github_credential_preflight", fake_gcm)

    rc = cli._cmd_doctor()
    assert rc == 1  # stale binding finding reported
    err = capsys.readouterr().err
    assert "stale account binding" in err
    assert "agent-codespaces cleanup" in err
    assert "gh auth login" not in err
    assert gcm_checked == ["alice"]
    assert "unmapped-org" not in gcm_checked


def test_cleanup_stale_preserves_bindings_and_files_when_one_account_fails_and_another_is_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    bob_cfg = ssh_dir / "cs-bob.config"
    bob_cfg.write_text("Host cs-bob", encoding="utf-8")
    account_binding.bind("cs-bob", "bob", "bob/repo")
    account_binding.bind("cs-alice-gone", "alice", "alice/repo")

    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "bob"))
    monkeypatch.setattr(
        gh_account, "account_inventory",
        lambda: gh_account.AccountInventory(accounts=("alice", "bob")),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "bob":
            raise RuntimeError("gh codespace list failed (account bob): HTTP 503")
        return []

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)

    removed = lifecycle.cleanup_stale()
    assert removed["ssh_configs"] == []
    assert bob_cfg.exists()
    assert account_binding.bound_account("cs-bob") == "bob"
    # Alice's own listing succeeded completely (< 50), so her absent binding is pruned.
    assert removed["account_bindings"] == ["cs-alice-gone (alice)"]
    assert account_binding.bound_account("cs-alice-gone") is None


def test_cleanup_stale_preserves_same_named_codespace_and_post_snapshot_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    account_binding.bind("cs-dup", "bob", "bob/repo")
    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "bob"))

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "alice":
            # Simulate a concurrent bind created after cleanup snapshotted bindings.
            account_binding.bind("cs-new-concurrent", "alice", "alice/new")
            return [lifecycle.CodespaceInfo(
                name="cs-dup", display_name="dup", repository="alice/repo",
                branch="main", state="Available", machine="large", account="alice",
            )]
        return [lifecycle.CodespaceInfo(
            name="cs-dup", display_name="dup", repository="bob/repo",
            branch="main", state="Available", machine="large", account="bob",
        )]

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    removed = lifecycle.cleanup_stale()
    assert removed["account_bindings"] == []
    assert account_binding.bound_account("cs-dup") == "bob"
    assert account_binding.bound_account("cs-new-concurrent") == "alice"


def test_cleanup_stale_prunes_unauthenticated_stale_org_binding_and_deleted_codespace(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    account_binding.bind("cs-live-ok", "alice", "contoso-org/app")
    account_binding.bind("cs-org-stale", "contoso-org", "contoso-org/app")
    account_binding.bind("cs-deleted", "alice", "contoso-org/app")

    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
    )
    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "contoso-org"))
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")
    monkeypatch.setattr(
        gh_account, "is_account_confirmed_unauthenticated",
        lambda acct: acct == "contoso-org",
    )

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "contoso-org":
            raise RuntimeError(
                "Selected CodeSpace credential for 'contoso-org' is unavailable; no ambient fallback."
            )
        return [lifecycle.CodespaceInfo(
            name="cs-live-ok", display_name="ok", repository="contoso-org/app",
            branch="main", state="Available", machine="large", account="alice",
        )]

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)

    dry = lifecycle.cleanup_stale(dry_run=True)
    assert sorted(dry["account_bindings"]) == ["cs-deleted (alice)", "cs-org-stale (contoso-org)"]
    assert account_binding.bound_account("cs-org-stale") == "contoso-org"

    assert cli.main(["cleanup"]) == 0
    out = capsys.readouterr().out
    assert "Stale account bindings (2):" in out
    assert "cs-org-stale (contoso-org)" in out
    assert account_binding.bound_account("cs-live-ok") == "alice"
    assert account_binding.bound_account("cs-org-stale") is None
    assert account_binding.bound_account("cs-deleted") is None


def test_list_leases_raises_timeout_error_only_when_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordination, "list_leases", _REAL_LIST_LEASES)
    monkeypatch.setattr(coordination, "_aw", lambda: "agent-worktrees")
    with patch(
        "agent_codespaces.coordination.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["agent-worktrees", "lease", "list"], 45.0),
    ):
        assert coordination.list_leases(strict=True) is None
        with pytest.raises(coordination.LeaseTimeoutError, match="timed out after 45s"):
            coordination.list_leases(strict=True, raise_on_timeout=True)


def test_list_leases_translates_explicit_context_timeout_and_preserves_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(coordination, "list_leases", _REAL_LIST_LEASES)
    monkeypatch.setattr(worktrees, "explicit_context", lambda: True)

    def timeout_run(*_args: str, **_kw: object) -> subprocess.CompletedProcess[str] | None:
        cause = subprocess.TimeoutExpired(["agent-worktrees", "lease", "list"], 45.0)
        raise ContextRefused("Same-cell worktrees invocation failed: timed out") from cause

    monkeypatch.setattr(worktrees, "run", timeout_run)
    with pytest.raises(ContextRefused):
        coordination.list_leases(strict=True, raise_on_timeout=False)
    with pytest.raises(coordination.LeaseTimeoutError, match="timed out after 45s"):
        coordination.list_leases(strict=True, raise_on_timeout=True)

    def genuine_refusal(*_args: str, **_kw: object) -> subprocess.CompletedProcess[str] | None:
        raise ContextRefused("Receipt mismatch")

    monkeypatch.setattr(worktrees, "run", genuine_refusal)
    with pytest.raises(ContextRefused, match="Receipt mismatch"):
        coordination.list_leases(strict=True, raise_on_timeout=True)


def test_plan_creation_reports_lease_listing_timeout_as_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(reuse, "local_custody_snapshot", lambda: ({}, {}))

    def timeout_list_leases(**kwargs: object) -> dict[str, coordination.L2Lease] | None:
        assert kwargs.get("strict") is True
        assert kwargs.get("raise_on_timeout") is True
        raise coordination.LeaseTimeoutError("agent-worktrees lease list timed out after 45s")

    monkeypatch.setattr(coordination, "list_leases", timeout_list_leases)
    decision = allocation.plan_creation(
        "contoso-org/app",
        config_mod.CodespacesConfig(),
        "alice",
        {"GH_TOKEN": "tok"},
    )
    assert decision.action == allocation.ALLOC_PRESSURE
    assert decision.codespace is None
    assert "timed out" in decision.reason
    assert "unconfirmed" not in decision.reason


def test_is_account_confirmed_unauthenticated_distinguishes_absence_from_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(picker_auth, "credential_token", lambda _login: None)
    monkeypatch.setattr(shutil, "which", lambda _cmd: "gh")

    with patch(
        "agent_codespaces.gh_account.subprocess.run",
        return_value=subprocess.CompletedProcess(
            ["gh"], 1, "", "no oauth token found for github.com account contoso-org\n",
        ),
    ):
        assert gh_account.is_account_confirmed_unauthenticated("contoso-org") is True

    with patch(
        "agent_codespaces.gh_account.subprocess.run",
        side_effect=subprocess.TimeoutExpired(["gh"], 5),
    ):
        assert gh_account.is_account_confirmed_unauthenticated("bob") is False

    monkeypatch.setattr(picker_auth, "credential_token", lambda _login: "oauth-tok")
    assert gh_account.is_account_confirmed_unauthenticated("bob") is False

    monkeypatch.setattr(picker_auth, "credential_token", lambda _login: None)
    monkeypatch.setenv("GH_TOKEN", "ambient-tok")
    monkeypatch.setattr(allocation, "_environment_context", lambda _tok, **_kw: ("bob", {}))
    assert gh_account.is_account_confirmed_unauthenticated("bob") is False

    # Ambient token owned by Alice does not prevent confirming contoso-org is unauthenticated.
    monkeypatch.setattr(allocation, "_environment_context", lambda _tok, **_kw: ("alice", {}))
    with patch(
        "agent_codespaces.gh_account.subprocess.run",
        return_value=subprocess.CompletedProcess(
            ["gh"], 1, "", "no oauth token found for github.com account contoso-org\n",
        ),
    ):
        assert gh_account.is_account_confirmed_unauthenticated("contoso-org") is True

    # Failed ambient-token identity check remains unknown (False).
    monkeypatch.setattr(
        allocation, "_environment_context",
        lambda _tok, **_kw: (_ for _ in ()).throw(RuntimeError("api failed")),
    )
    assert gh_account.is_account_confirmed_unauthenticated("contoso-org") is False


def test_cleanup_preserves_state_on_unconfirmed_credential_failure_and_malformed_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir()
    bob_cfg = ssh_dir / "cs-bob.config"
    bob_cfg.write_text("Host cs-bob", encoding="utf-8")
    account_binding.bind("cs-bob", "bob", "bob/repo")
    account_binding.bind("cs-alice", "alice", "alice/repo")

    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "bob"))
    monkeypatch.setattr(
        gh_account, "account_inventory",
        lambda: gh_account.AccountInventory(accounts=("alice",)),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")
    # Token lookup timed out -> NOT confirmed unauthenticated!
    monkeypatch.setattr(gh_account, "is_account_confirmed_unauthenticated", lambda _acct: False)

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "bob":
            raise RuntimeError(
                "Selected CodeSpace credential for 'bob' is unavailable; no ambient fallback."
            )
        return []

    real_under = lifecycle._list_codespaces_under
    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    removed = lifecycle.cleanup_stale()
    assert removed["ssh_configs"] == []
    assert bob_cfg.exists()
    assert account_binding.bound_account("cs-bob") == "bob"

    # Malformed / empty JSON output during cleanup must NOT authorize binding deletion.
    account_binding.bind("cs-alice", "alice", "alice/repo")
    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice",))
    monkeypatch.setattr(lifecycle, "_list_codespaces_under", real_under)
    monkeypatch.setattr(gh_account, "env_for_account", lambda _login: {"GH_TOKEN": "tok"})
    with patch(
        "agent_codespaces.lifecycle.subprocess.run",
        return_value=subprocess.CompletedProcess(["gh"], 0, "{not valid json", ""),
    ):
        malformed_removed = lifecycle.cleanup_stale()
    assert malformed_removed["account_bindings"] == []
    assert account_binding.bound_account("cs-alice") == "alice"


def test_gh_auth_preflight_retains_failed_account_binding_when_another_lists_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    status_with_failed_bob = _GH_STATUS_ALICE + """
  X Failed to log in to github.com account bob (keyring)
  - The token in keyring is invalid.
"""
    bindings = [
        account_binding.AccountBinding(codespace="cs-bob", account="bob", bound_at=1.0, repo="bob/repo"),
    ]
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(picker_auth, "authorized_configs", lambda: {})
    monkeypatch.setattr(
        gh_account, "account_inventory", lambda: gh_account.AccountInventory(accounts=("alice",)),
    )

    def fake_candidates(
        *, on_account: Callable[[str | None], None] | None = None, concurrent: bool = False,
    ) -> tuple[str | None, ...]:
        for login in ("alice", "bob"):
            if on_account is not None:
                on_account(login)
        return ("alice", "bob")

    monkeypatch.setattr(account_candidates, "candidates", fake_candidates)

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "bob":
            raise RuntimeError("Selected CodeSpace credential for 'bob' is unavailable")
        return []

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    msgs = auth_preflight.gh_auth_preflight(
        lambda: (1, status_with_failed_bob),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert any("bob" in m and "not logged in" in m for m in msgs)


def test_gh_auth_preflight_recognizes_provider_backed_bound_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bindings = [
        account_binding.AccountBinding(
            codespace="cs-oauth", account="oauth-user", bound_at=1.0, repo="org/app",
        ),
    ]
    live_cs = lifecycle.CodespaceInfo(
        name="cs-oauth", display_name="oauth", repository="org/app",
        branch="main", state="Available", machine="large", account="oauth-user",
    )
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(
        picker_auth, "authorized_configs", lambda: {"oauth-user": Path("synthetic-oauth")},
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: gh_account.AccountInventory())
    monkeypatch.setattr(lifecycle, "list_codespaces", lambda **_kw: [live_cs])

    msgs = auth_preflight.gh_auth_preflight(
        lambda: (0, _GH_STATUS_ALICE),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert msgs == []


def test_picker_auth_probe_excludes_confirmed_unauthenticated_remapped_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice", "bob": "alice"},
    )
    reports = SimpleNamespace(active_plugins=SimpleNamespace(), config_d=SimpleNamespace())
    monkeypatch.setattr(picker_auth, "authorized_configs", lambda: {})
    monkeypatch.setattr(picker_auth, "credential_token", lambda _login: None)
    monkeypatch.setattr(
        account_binding, "bound_accounts_or_raise", lambda: ("contoso-org", "bob"),
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(
        gh_account, "is_account_confirmed_unauthenticated",
        lambda acct: acct == "contoso-org",
    )
    monkeypatch.setattr(config_mod, "scan_config_providers", lambda **_kw: reports)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda: "alice")
    monkeypatch.setattr(picker_auth, "status", lambda: (0, _GH_STATUS_ALICE_AND_BOB))

    notified: list[str | None] = []
    read = account_candidates.read_candidates(on_account=notified.append, concurrent=False)
    assert read.accounts == ("alice", "bob")
    assert "contoso-org" not in notified

    probe = picker_auth.probe()
    assert probe["status"] == "ready"
    rows = probe["accounts"]
    assert isinstance(rows, list)
    probed_accounts = [row["account"] for row in rows]
    assert probed_accounts == ["alice", "bob"]


def test_serial_candidate_read_checks_retained_remapped_binding_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"bob": "alice"},
    )
    reports = SimpleNamespace(active_plugins=SimpleNamespace(), config_d=SimpleNamespace())
    checks: list[str] = []

    def check_unauth(acct: str | None) -> bool:
        checks.append(acct or "")
        return False

    monkeypatch.setattr(picker_auth, "authorized_configs", lambda: {})
    monkeypatch.setattr(account_binding, "bound_accounts_or_raise", lambda: ("bob",))
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(gh_account, "is_account_confirmed_unauthenticated", check_unauth)
    monkeypatch.setattr(config_mod, "scan_config_providers", lambda **_kw: reports)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda: "alice")

    read = account_candidates.read_candidates(concurrent=False)
    assert read.accounts == ("alice", "bob")
    assert checks == ["bob"]


def test_cleanup_stale_with_real_candidate_reader_prunes_excluded_remapped_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    account_binding.bind("cs-live", "alice", "contoso-org/app")
    account_binding.bind("cs-org-excluded", "contoso-org", "contoso-org/app")

    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
    )
    reports = SimpleNamespace(active_plugins=SimpleNamespace(), config_d=SimpleNamespace())
    monkeypatch.setattr(picker_auth, "authorized_configs", lambda: {})
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(
        gh_account, "is_account_confirmed_unauthenticated",
        lambda acct: acct == "contoso-org",
    )
    monkeypatch.setattr(config_mod, "scan_config_providers", lambda **_kw: reports)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")

    listed_accounts: list[str | None] = []

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        listed_accounts.append(login)
        assert login != "contoso-org", "real candidate reader must exclude confirmed-unauth org"
        return [lifecycle.CodespaceInfo(
            name="cs-live", display_name="live", repository="contoso-org/app",
            branch="main", state="Available", machine="large", account="alice",
        )]

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    removed = lifecycle.cleanup_stale()
    assert listed_accounts == ["alice"]
    assert removed["account_bindings"] == ["cs-org-excluded (contoso-org)"]
    assert account_binding.bound_account("cs-org-excluded") is None
    assert account_binding.bound_account("cs-live") == "alice"


def test_cleanup_protects_configured_fallback_account_absent_from_inv_accounts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    account_binding.bind("cs-bob-cfg", "bob", "bob/repo")

    routing = gh_account.AccountInventory(
        accounts=("alice",), unmapped_owner_fallback=True,
    )
    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "bob"))
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")
    monkeypatch.setattr(
        config_mod, "load_merged_config",
        lambda **_kw: SimpleNamespace(repos={"bob/repo": object()}),
    )
    monkeypatch.setattr(gh_account, "is_account_confirmed_unauthenticated", lambda acct: acct == "bob")

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "bob":
            raise RuntimeError("Selected CodeSpace credential for 'bob' is unavailable")
        return []

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    removed = lifecycle.cleanup_stale()
    assert removed["account_bindings"] == []
    assert account_binding.bound_account("cs-bob-cfg") == "bob"


def test_concurrent_listing_propagates_strict_decode_context_to_worker_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_candidates(
        *, on_account: Callable[[str | None], None] | None = None, concurrent: bool = False,
    ) -> tuple[str | None, ...]:
        for login in ("alice", "bob"):
            if on_account is not None:
                on_account(login)
        return ("alice", "bob")

    monkeypatch.setattr(account_candidates, "candidates", fake_candidates)
    monkeypatch.setattr(gh_account, "env_for_account", lambda login: {"GH_TOKEN": f"tok-{login}"})

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        env = kwargs.get("env")
        assert isinstance(env, dict)
        if env.get("GH_TOKEN") == "tok-bob":
            return subprocess.CompletedProcess(argv, 0, "{malformed", "")
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    with patch("agent_codespaces.lifecycle.subprocess.run", side_effect=fake_run):
        rows, prov = auth_preflight._live_codespaces_with_provenance()
    assert rows == []
    assert prov is not None
    assert "alice" in getattr(prov, "complete_accounts")
    assert "bob" not in getattr(prov, "complete_accounts")
    assert "bob" in getattr(prov, "failed_accounts")


def test_capture_complete_live_names_returns_none_on_partial_empty_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(account_candidates, "candidates", lambda **_kw: ("alice", "bob"))

    def fake_under(login: str | None) -> list[lifecycle.CodespaceInfo]:
        if login == "bob":
            raise RuntimeError("gh codespace list failed (account bob): HTTP 503")
        return []

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fake_under)
    assert account_binding.capture_complete_live_names(lifecycle.list_codespaces) is None
