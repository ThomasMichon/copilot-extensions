"""Tests for stale account-binding isolation/cleanup and lease-list timeout reporting."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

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
)

_REAL_LIST_LEASES = coordination.list_leases

_GH_STATUS_ALICE = """github.com
  x Logged in to github.com account alice (keyring)
  - Active account: true
  - Token scopes: 'codespace', 'gist', 'read:org', 'repo'
"""


def _redirect_binding_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(account_binding, "BINDINGS_FILE", tmp_path / "account-bindings.json")
    monkeypatch.setattr(account_binding, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(account_binding, "_LOCK_FILE", tmp_path / "account-bindings.lock")
    monkeypatch.setattr(account_binding, "ensure_runtime_dir", lambda: None)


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
def test_read_candidates_excludes_remapped_org_binding(
    monkeypatch: pytest.MonkeyPatch, concurrent: bool,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
    )
    reports = SimpleNamespace(active_plugins=SimpleNamespace(), config_d=SimpleNamespace())
    monkeypatch.setattr(picker_auth, "authorized_configs", lambda: {})
    monkeypatch.setattr(account_binding, "bound_accounts_or_raise", lambda: ("contoso-org", "bob"))
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(config_mod, "scan_config_providers", lambda **_kw: reports)
    monkeypatch.setattr(
        config_mod, "load_merged_config",
        lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda: "alice")

    result = account_candidates.read_candidates(concurrent=concurrent)
    assert result.accounts == ("alice", "bob")
    assert result.bound_accounts == ("contoso-org", "bob")


@pytest.mark.parametrize("concurrent", [False, True])
def test_list_codespaces_returns_empty_when_valid_account_succeeds_and_stale_fails(
    monkeypatch: pytest.MonkeyPatch, concurrent: bool,
) -> None:
    monkeypatch.setattr(
        account_candidates, "candidates",
        lambda *, on_account=None, concurrent=False: (
            (on_account("alice") if on_account else None),
            (on_account("stale-org") if on_account else None),
        ) and ("alice", "stale-org"),
    )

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
    monkeypatch.setattr(
        account_candidates, "candidates",
        lambda *, on_account=None, concurrent=False: (
            (on_account("alice") if on_account else None),
        ) and ("alice",),
    )

    def fail_under(_login: str | None) -> list[lifecycle.CodespaceInfo]:
        raise RuntimeError("gh codespace list failed: network down")

    monkeypatch.setattr(lifecycle, "_list_codespaces_under", fail_under)
    with pytest.raises(RuntimeError, match="network down"):
        lifecycle.list_codespaces(concurrent=concurrent)


def test_get_codespace_status_ignores_remapped_org_in_bound_accounts_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)
    monkeypatch.setattr(gh_account, "mapped_accounts", lambda: routing.accounts)
    monkeypatch.setattr(account_binding, "bound_account_or_raise", lambda _name: None)
    monkeypatch.setattr(account_binding, "bound_accounts_or_raise", lambda: ("contoso-org",))

    probed: list[str | None] = []

    def fake_status(
        _name: str, account: str | None, **_kw: object,
    ) -> tuple[bool, str | None]:
        probed.append(account)
        if account == "contoso-org":
            raise AssertionError("must not probe remapped org owner")
        return (True, "Available") if account == "alice" else (False, None)

    monkeypatch.setattr(lifecycle, "_get_codespace_status_under", fake_status)
    exists, state, resolved = lifecycle.get_codespace_status_with_account("cs-other")
    assert (exists, state, resolved) == (True, "Available", "alice")
    assert probed == ["alice"]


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

    accounts, uses_ambient = auth_preflight.codespace_scope_accounts(live_only=True)
    assert accounts == ("alice",)
    assert uses_ambient is False


def test_gh_auth_preflight_reports_live_owner_mismatch_and_unauthenticated_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    live_cs = lifecycle.CodespaceInfo(
        name="cs-live", display_name="cs-live", repository="other-org/app",
        branch="main", state="Available", machine="large", account="alice",
    )
    bindings = [
        account_binding.AccountBinding(
            codespace="cs-live", account="other-org", bound_at=1.0, repo="other-org/app",
        ),
    ]
    monkeypatch.setattr(account_binding, "list_bindings", lambda: bindings)
    monkeypatch.setattr(
        config_mod, "load_merged_config", lambda **_kw: SimpleNamespace(repos={}),
    )
    monkeypatch.setattr(gh_account, "account_inventory", lambda: gh_account.AccountInventory())
    monkeypatch.setattr(lifecycle, "list_codespaces", lambda **_kw: [live_cs])

    msgs = auth_preflight.gh_auth_preflight(
        lambda: (0, _GH_STATUS_ALICE),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert len(msgs) == 1
    assert "stale account binding" in msgs[0]
    assert "instead of live owner 'alice'" in msgs[0]
    assert "agent-codespaces cleanup" in msgs[0]
    assert "gh auth login" not in msgs[0]

    # When listing fails (live=None), an unauthenticated bound-only account is still
    # reported as a stale binding rather than suggesting `gh auth login`.
    monkeypatch.setattr(
        lifecycle, "list_codespaces",
        lambda **_kw: (_ for _ in ()).throw(RuntimeError("offline")),
    )
    monkeypatch.setattr(gh_account, "active_account", lambda **_kw: "alice")
    offline_msgs = auth_preflight.gh_auth_preflight(
        lambda: (0, _GH_STATUS_ALICE),
        lambda login: f"run: gh auth login -h github.com (account {login})",
    )
    assert any("stale account binding" in m and "agent-codespaces cleanup" in m for m in offline_msgs)
    assert not any("gh auth login" in m for m in offline_msgs)


def test_cleanup_stale_prunes_stale_and_remapped_account_bindings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    monkeypatch.setattr(lifecycle, "RUNTIME_DIR", tmp_path)
    account_binding.bind("cs-live-ok", "alice", "contoso-org/app")
    account_binding.bind("cs-live-org", "contoso-org", "contoso-org/app")
    account_binding.bind("cs-deleted", "bob", "other/repo")

    routing = gh_account.AccountInventory(
        accounts=("alice",),
        owners={"contoso-org": "alice"},
    )
    live = [
        lifecycle.CodespaceInfo(
            name="cs-live-ok", display_name="ok", repository="contoso-org/app",
            branch="main", state="Available", machine="large", account="alice",
        ),
        lifecycle.CodespaceInfo(
            name="cs-live-org", display_name="org", repository="contoso-org/app",
            branch="main", state="Available", machine="large", account="alice",
        ),
    ]
    monkeypatch.setattr(lifecycle, "list_codespaces", lambda: live)
    monkeypatch.setattr(gh_account, "account_inventory", lambda: routing)

    dry = lifecycle.cleanup_stale(dry_run=True)
    assert sorted(dry["account_bindings"]) == ["cs-deleted (bob)", "cs-live-org (contoso-org)"]
    assert account_binding.bound_account("cs-live-org") == "contoso-org"
    assert account_binding.bound_account("cs-deleted") == "bob"

    rc = cli.main(["cleanup"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Stale account bindings (2):" in out
    assert "cs-live-org (contoso-org)" in out
    assert account_binding.bound_account("cs-live-ok") == "alice"
    assert account_binding.bound_account("cs-live-org") is None
    assert account_binding.bound_account("cs-deleted") is None


def test_prune_stale_bindings_preserves_unlisted_on_incomplete_page_but_drops_remapped_org(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    _redirect_binding_store(monkeypatch, tmp_path)
    account_binding.bind("cs-page2-valid", "alice", "contoso-org/app")
    account_binding.bind("cs-page2-org", "contoso-org", "contoso-org/app")

    removed = account_binding.prune_stale_bindings(
        {},
        complete_listing=False,
        is_remapped_owner=lambda acct: acct == "contoso-org",
    )
    assert removed == ["cs-page2-org (contoso-org)"]
    assert account_binding.bound_account("cs-page2-valid") == "alice"
    assert account_binding.bound_account("cs-page2-org") is None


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
