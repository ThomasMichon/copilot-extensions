"""Tests for the never-wedge obligation-reclaim resolvers (sweep module)."""
from __future__ import annotations

import types

from agent_worktrees import obligations, sweep, tracking, tracking_claims


def _rec(*states: str) -> tracking.WorktreeRecord:
    return tracking.WorktreeRecord(
        worktree_id="wt-owner", branch="worktree/wt-owner",
        worktree_path="/x", repo="p", machine="m", platform="windows",
        started_at="t", last_resumed_at="t", resume_count=0, title=None,
        status="active", completed_at=None,
        resources=[tracking.ResourceClaim(kind="worktree", ref=f"m/p/c{i}", state=s)
                   for i, s in enumerate(states)],
    )


# ── load_claim_child_record ──────────────────────────────────────────────────

def test_load_claim_child_record_recognizes_legacy_wsl_owner_ref(tmp_path, monkeypatch):
    """A record-scoped legacy pre-split WSL child ref (bare native-host name)
    is still judgeable locally -- not deferred to the cross-machine lease
    mirror -- when the on-disk record carries explicit platform=wsl evidence
    consistent with it."""
    from agent_worktrees import config as cfg

    anchor = tmp_path / "source"
    anchor.mkdir()
    config = cfg.Config(
        srcroot=str(tmp_path), machine="example-host-wsl", platform="wsl",
        repo_name="example",
        repos={"example": cfg.RepoConfig(anchor=str(anchor), worktree_root=str(tmp_path / "trees"))},
    )
    directory = tmp_path / "example" / "worktrees"
    directory.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: tmp_path / (project or "example"))
    monkeypatch.setattr(cfg, "detect_platform", lambda: "wsl")
    monkeypatch.setattr(cfg, "load_machines_yaml", lambda *_a, **_k: {})
    monkeypatch.setattr(cfg, "load_project_config", lambda _project, **_kwargs: config)
    checkout = tmp_path / "trees" / "legacy-child"
    checkout.mkdir(parents=True)
    tracking.create_new_record(
        "legacy-child", "worktree/legacy-child", str(checkout), "example",
        "example-host", "wsl", directory,
    )
    record, judgeable = sweep.load_claim_child_record(
        "example-host/example/legacy-child", config,
    )
    assert judgeable is True
    assert record is not None
    assert record.machine == "example-host"


# ── gone_of ──────────────────────────────────────────────────────────────────

def test_gone_of_maps_claimant_liveness(monkeypatch):
    import agent_worktrees.claimant as claimant
    monkeypatch.setattr(claimant, "local_claimant_alive", lambda ref: False)
    assert sweep.gone_of("m/p/c") is True     # not alive -> gone
    monkeypatch.setattr(claimant, "local_claimant_alive", lambda ref: True)
    assert sweep.gone_of("m/p/c") is False    # alive -> present
    monkeypatch.setattr(claimant, "local_claimant_alive", lambda ref: None)
    assert sweep.gone_of("m/p/c") is None     # cross-machine/unknown -> spare


# ── safe_of ──────────────────────────────────────────────────────────────────

def test_safe_of_non_worktree_kind_is_spare():
    claim = tracking.ResourceClaim(kind="codespace", ref="m/p/cs", state="active")
    assert sweep.safe_of(claim, types.SimpleNamespace()) is None


def test_safe_of_finalized_child_is_safe(monkeypatch):
    monkeypatch.setattr(sweep, "load_claim_child_record",
                        lambda ref, config: (types.SimpleNamespace(status="finalized"), True))
    claim = tracking.ResourceClaim(kind="worktree", ref="m/p/c", state="active")
    assert sweep.safe_of(claim, types.SimpleNamespace()) is True


def test_safe_of_orphaned_child_is_unsafe(monkeypatch):
    monkeypatch.setattr(sweep, "load_claim_child_record",
                        lambda ref, config: (types.SimpleNamespace(status="orphaned"), True))
    claim = tracking.ResourceClaim(kind="worktree", ref="m/p/c", state="active")
    assert sweep.safe_of(claim, types.SimpleNamespace()) is False


def test_safe_of_active_child_defers_to_branch_check(monkeypatch):
    monkeypatch.setattr(sweep, "load_claim_child_record",
                        lambda ref, config: (types.SimpleNamespace(status="active"), True))
    monkeypatch.setattr(sweep, "child_branch_merged", lambda child, ref, config: True)
    claim = tracking.ResourceClaim(kind="worktree", ref="m/p/c", state="active")
    assert sweep.safe_of(claim, types.SimpleNamespace()) is True


# ── make_resolvers / self_heal ───────────────────────────────────────────────

def test_make_resolvers_binds_config(monkeypatch):
    seen = {}
    monkeypatch.setattr(sweep, "safe_of", lambda claim, config: seen.setdefault("cfg", config))
    monkeypatch.setattr(sweep, "gone_of", lambda ref: seen.setdefault("gone_ref", ref) or None)
    conf = types.SimpleNamespace(tag="C")
    g, s = sweep.make_resolvers(conf)
    wt = tracking.ResourceClaim(kind="worktree", ref="m/p/c", state="active")
    # Both resolvers take the CLAIM now and route a worktree kind to gone_of/safe_of.
    g(wt)
    s(wt)
    assert seen["cfg"] is conf and seen["gone_ref"] == "m/p/c"


# ── leaseable-kind reclaim via the lease disposition mirror (item 2) ──────────

def test_lease_disposition_reads_context(monkeypatch):
    from agent_worktrees import lease_config, lease_store
    snap = types.SimpleNamespace(
        record=types.SimpleNamespace(context={"disposition": "at-rest"}))
    monkeypatch.setattr(lease_config, "load_lease_settings", lambda: object())
    monkeypatch.setattr(lease_store, "GitLeaseStore",
                        lambda s: types.SimpleNamespace(inspect=lambda kind, ref: snap))
    assert sweep.lease_disposition_of("codespace", "box", types.SimpleNamespace()) == "at-rest"


def test_lease_disposition_absent_or_error_is_none(monkeypatch):
    from agent_worktrees import lease_config, lease_store
    # Absent lease -> None.
    monkeypatch.setattr(lease_config, "load_lease_settings", lambda: object())
    monkeypatch.setattr(lease_store, "GitLeaseStore",
                        lambda s: types.SimpleNamespace(inspect=lambda kind, ref: None))
    assert sweep.lease_disposition_of("codespace", "box", types.SimpleNamespace()) is None
    # Unconfigured store (raises) -> None (degrade-safe).
    def _raise():
        raise RuntimeError("no store configured")
    monkeypatch.setattr(lease_config, "load_lease_settings", _raise)
    assert sweep.lease_disposition_of("codespace", "box", types.SimpleNamespace()) is None


def test_leaseable_settled_only_on_settled_disposition(monkeypatch):
    claim = tracking.ResourceClaim(kind="codespace", ref="box", state="active")
    for disp in ("at-rest", "released", "abandoned"):
        monkeypatch.setattr(sweep, "lease_disposition_of", lambda k, r, c, d=disp: d)
        assert sweep.leaseable_settled(claim, types.SimpleNamespace()) is True
    for disp in ("active", None):
        monkeypatch.setattr(sweep, "lease_disposition_of", lambda k, r, c, d=disp: d)
        assert sweep.leaseable_settled(claim, types.SimpleNamespace()) is None


def test_claim_gone_and_safe_route_codespace_to_lease_mirror(monkeypatch):
    monkeypatch.setattr(sweep, "leaseable_settled", lambda claim, config: True)
    cs = tracking.ResourceClaim(kind="codespace", ref="box", state="active")
    assert sweep.claim_gone(cs, types.SimpleNamespace()) is True
    assert sweep.claim_safe(cs, types.SimpleNamespace()) is True


def test_claim_gone_and_safe_route_task_to_lease_mirror(monkeypatch):
    # A task-kind claim (#2584 follow-up) also routes through the lease
    # mirror -- same dispatch as codespace/container, but through
    # task_claim_registry's 4-tier origin resolver (see the dedicated
    # lease_disposition_of test below).
    monkeypatch.setattr(sweep, "leaseable_settled", lambda claim, config: True)
    task = tracking.ResourceClaim(kind="task", ref="task-1", state="active")
    assert sweep.claim_gone(task, types.SimpleNamespace()) is True
    assert sweep.claim_safe(task, types.SimpleNamespace()) is True


def test_lease_disposition_for_task_uses_task_claim_registry(monkeypatch):
    from agent_worktrees import lease_store, task_claim_registry
    snap = types.SimpleNamespace(
        record=types.SimpleNamespace(context={"disposition": "released"}))
    monkeypatch.setattr(task_claim_registry, "load_task_claim_settings", lambda config=None: object())
    monkeypatch.setattr(lease_store, "GitLeaseStore",
                        lambda s: types.SimpleNamespace(inspect=lambda kind, ref: snap))
    assert sweep.lease_disposition_of("task", "task-1", types.SimpleNamespace()) == "released"


def test_claim_gone_safe_unknown_kind_is_spare():
    other = tracking.ResourceClaim(kind="bridge", ref="s", state="active")
    assert sweep.claim_gone(other, types.SimpleNamespace()) is None
    assert sweep.claim_safe(other, types.SimpleNamespace()) is None


# ── session claims (Phase 8, worktree-finality-and-obligations) ─────────────

def test_session_claim_gone_true_when_process_dead(monkeypatch):
    claim = tracking.ResourceClaim(kind="session", ref="m/p/wt#sess-1", state="active")
    rec = types.SimpleNamespace()
    monkeypatch.setattr(
        sweep, "load_claim_child_record", lambda ref, config: (rec, True),
    )
    import agent_worktrees.sessions as sessions_mod
    monkeypatch.setattr(
        sessions_mod, "session_id_is_live",
        lambda r, sid: sid == "sess-1" and False,
    )
    assert sweep.session_claim_gone(claim, types.SimpleNamespace()) is True


def test_session_claim_gone_false_when_process_alive(monkeypatch):
    claim = tracking.ResourceClaim(kind="session", ref="m/p/wt#sess-1", state="active")
    rec = types.SimpleNamespace()
    monkeypatch.setattr(
        sweep, "load_claim_child_record", lambda ref, config: (rec, True),
    )
    import agent_worktrees.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "session_id_is_live", lambda r, sid: True)
    assert sweep.session_claim_gone(claim, types.SimpleNamespace()) is False


def test_session_claim_gone_true_when_owning_record_is_entirely_gone(monkeypatch):
    claim = tracking.ResourceClaim(kind="session", ref="m/p/wt#sess-1", state="active")
    monkeypatch.setattr(sweep, "load_claim_child_record", lambda ref, config: (None, True))
    assert sweep.session_claim_gone(claim, types.SimpleNamespace()) is True


def test_session_claim_gone_spare_when_cross_machine(monkeypatch):
    claim = tracking.ResourceClaim(kind="session", ref="other-machine/p/wt#sess-1", state="active")
    monkeypatch.setattr(sweep, "load_claim_child_record", lambda ref, config: (None, False))
    assert sweep.session_claim_gone(claim, types.SimpleNamespace()) is None


def test_session_claim_gone_spare_when_ref_has_no_session():
    claim = tracking.ResourceClaim(kind="session", ref="m/p/wt", state="active")
    assert sweep.session_claim_gone(claim, types.SimpleNamespace()) is None


def test_claim_gone_and_safe_route_session_to_session_resolver(monkeypatch):
    claim = tracking.ResourceClaim(kind="session", ref="m/p/wt#sess-1", state="active")
    monkeypatch.setattr(sweep, "session_claim_gone", lambda c, config: True)
    assert sweep.claim_gone(claim, types.SimpleNamespace()) is True
    # safe mirrors gone's own verdict for the session kind (no second probe).
    assert sweep.claim_safe(claim, types.SimpleNamespace()) is True


def test_sweep_reclaims_a_session_claim_whose_process_is_confirmed_dead(monkeypatch):
    rec = tracking.WorktreeRecord(
        worktree_id="wt-sess", branch="worktree/wt-sess", worktree_path="/x",
        repo="p", machine="m", platform="windows",
        started_at="t", last_resumed_at="t", resume_count=0, title=None,
        status="active", completed_at=None,
        resources=[tracking.ResourceClaim(
            kind="session", ref="m/p/wt-sess#dead-sess", state="active",
        )],
    )
    monkeypatch.setattr(sweep, "load_claim_child_record", lambda ref, config: (rec, True))
    import agent_worktrees.sessions as sessions_mod
    monkeypatch.setattr(sessions_mod, "session_id_is_live", lambda r, sid: False)
    flipped = sweep.self_heal(rec, types.SimpleNamespace(), save=False)
    assert len(flipped) == 1
    assert flipped[0].state == obligations.ABANDONED


def test_sweep_reclaims_at_rest_codespace_via_mirror(monkeypatch):
    # End-to-end through make_resolvers: an active codespace claim whose lease
    # mirror shows at-rest is abandoned; an active one with no mirror is spared.
    rec = tracking.WorktreeRecord(
        worktree_id="wt", branch="worktree/wt", worktree_path="/x", repo="p",
        machine="m", platform="windows", started_at="t", last_resumed_at="t",
        resume_count=0, title=None, status="active", completed_at=None,
        resources=[
            tracking.ResourceClaim(kind="codespace", ref="settled-box", state="active"),
            tracking.ResourceClaim(kind="codespace", ref="active-box", state="active"),
        ],
    )
    dispositions = {"settled-box": "at-rest", "active-box": None}
    monkeypatch.setattr(sweep, "lease_disposition_of",
                        lambda kind, ref, config: dispositions.get(ref))
    g, s = sweep.make_resolvers(types.SimpleNamespace())
    flipped = tracking.sweep_abandoned_obligations(rec, gone_of=g, safe_of=s, save=False)
    assert [c.ref for c in flipped] == ["settled-box"]
    assert rec.resources[0].state == "abandoned"
    assert rec.resources[1].state == "active"


# ── pr-kind reclaim via a GitHub merge check (pr-claim-accountability Ph1) ────

def _proc(returncode=0, stdout="", stderr=""):
    return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)


def test_github_pr_view_args_recognizes_forms():
    assert sweep._github_pr_view_args(
        "https://github.com/o/r/pull/12") == ["https://github.com/o/r/pull/12"]
    assert sweep._github_pr_view_args("o/r#34") == ["34", "--repo", "o/r"]
    # ADO url, bare number, junk -> None (the GitHub recognizer; ADO is matched
    # separately by _ado_pr_view_args).
    assert sweep._github_pr_view_args(
        "https://my-org.visualstudio.com/Example-Web/_git/example-web/pullrequest/9") is None
    assert sweep._github_pr_view_args("123") is None
    assert sweep._github_pr_view_args("") is None
    # Phase 6 canonical form (worktree-claims-transitive-finalization,
    # 2026-10-04) unwraps to the identical legacy shapes above.
    assert sweep._github_pr_view_args(
        tracking_claims.canonicalize_ref("pr", "o/r#34")) == ["34", "--repo", "o/r"]
    assert sweep._github_pr_view_args(
        tracking_claims.canonicalize_ref("pr", "https://github.com/o/r/pull/12")
    ) == ["https://github.com/o/r/pull/12"]


def test_pr_merged_true_only_on_merged(monkeypatch):
    monkeypatch.setattr(sweep.shutil, "which", lambda _: "gh")
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(0, '{"state": "MERGED"}'))
    assert sweep.pr_merged("o/r#1") is True
    for state in ("OPEN", "CLOSED"):
        monkeypatch.setattr(sweep.subprocess, "run",
                            lambda *a, s=state, **k: _proc(0, f'{{"state": "{s}"}}'))
        assert sweep.pr_merged("o/r#1") is None


def test_pr_merged_degrades_to_none(monkeypatch):
    # unrecognized ref (bare number / junk) -> never shells out
    monkeypatch.setattr(sweep.shutil, "which",
                        lambda _: (_ for _ in ()).throw(AssertionError("no shell")))
    assert sweep.pr_merged("123") is None
    assert sweep.pr_merged("not-a-ref") is None
    # gh missing
    monkeypatch.setattr(sweep.shutil, "which", lambda _: None)
    assert sweep.pr_merged("o/r#1") is None
    # gh error (e.g. wrong account / not visible) -> None
    monkeypatch.setattr(sweep.shutil, "which", lambda _: "gh")
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(1, stderr="could not resolve"))
    assert sweep.pr_merged("o/r#1") is None
    # unparseable json -> None
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(0, "not json"))
    assert sweep.pr_merged("o/r#1") is None


def test_ado_pr_view_args_recognizes_forms():
    # classic <org>.visualstudio.com -> org = https://<host>/
    assert sweep._ado_pr_view_args(
        "https://my-org.visualstudio.com/Example-Web/_git/example-web/pullrequest/2285417"
    ) == ["--id", "2285417", "--org", "https://my-org.visualstudio.com/"]
    # modern dev.azure.com/<org> -> org = https://dev.azure.com/<org>/
    assert sweep._ado_pr_view_args(
        "https://dev.azure.com/my-org/Example-Web/_git/example-web/pullrequest/2285417"
    ) == ["--id", "2285417", "--org", "https://dev.azure.com/my-org/"]
    # GitHub refs, bare number, junk -> None
    assert sweep._ado_pr_view_args("https://github.com/o/r/pull/12") is None
    assert sweep._ado_pr_view_args("o/r#34") is None
    assert sweep._ado_pr_view_args("123") is None
    assert sweep._ado_pr_view_args("") is None
    # Phase 6 canonical form unwraps to the identical legacy ADO shape.
    assert sweep._ado_pr_view_args(
        tracking_claims.canonicalize_ref(
            "pr",
            "https://dev.azure.com/my-org/Example-Web/_git/example-web/pullrequest/2285417",
        )
    ) == ["--id", "2285417", "--org", "https://dev.azure.com/my-org/"]


def test_ado_pr_merged_true_only_on_completed(monkeypatch):
    ado = "https://my-org.visualstudio.com/P/_git/r/pullrequest/9"
    monkeypatch.setattr(sweep.shutil, "which", lambda _: "az")
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(0, "completed\n"))
    assert sweep._ado_pr_merged(ado) is True
    assert sweep.pr_merged(ado) is True  # routes through the dispatcher too
    for status in ("active", "abandoned", "notSet"):
        monkeypatch.setattr(sweep.subprocess, "run",
                            lambda *a, s=status, **k: _proc(0, f"{s}\n"))
        assert sweep._ado_pr_merged(ado) is None


def test_ado_pr_merged_degrades_to_none(monkeypatch):
    ado = "https://dev.azure.com/o/p/_git/r/pullrequest/5"
    # non-ADO ref -> never shells out
    monkeypatch.setattr(sweep.shutil, "which",
                        lambda _: (_ for _ in ()).throw(AssertionError("no az")))
    assert sweep._ado_pr_merged("o/r#1") is None
    # az missing (no azure-devops CLI)
    monkeypatch.setattr(sweep.shutil, "which", lambda _: None)
    assert sweep._ado_pr_merged(ado) is None
    # az error (unauthenticated / not visible) -> None
    monkeypatch.setattr(sweep.shutil, "which", lambda _: "az")
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(1, stderr="not authenticated"))
    assert sweep._ado_pr_merged(ado) is None
    # empty / whitespace output -> None
    monkeypatch.setattr(sweep.subprocess, "run",
                        lambda *a, **k: _proc(0, "\n"))
    assert sweep._ado_pr_merged(ado) is None


def test_pr_merged_dispatches_github_vs_ado(monkeypatch):
    calls = []
    monkeypatch.setattr(sweep, "_github_pr_merged",
                        lambda ref: calls.append(("gh", ref)) or True)
    monkeypatch.setattr(sweep, "_ado_pr_merged",
                        lambda ref: calls.append(("ado", ref)) or True)
    assert sweep.pr_merged("o/r#7") is True
    assert sweep.pr_merged(
        "https://my-org.visualstudio.com/P/_git/r/pullrequest/8") is True
    assert sweep.pr_merged("123") is None  # unrecognized -> neither backend
    assert [c[0] for c in calls] == ["gh", "ado"]


def test_claim_gone_safe_route_pr_to_merge_check(monkeypatch):
    monkeypatch.setattr(sweep, "pr_merged", lambda ref: True)
    c = tracking.ResourceClaim(kind="pr", ref="o/r#7", state="active")
    assert sweep.claim_gone(c, types.SimpleNamespace()) is True
    assert sweep.claim_safe(c, types.SimpleNamespace()) is True
    monkeypatch.setattr(sweep, "pr_merged", lambda ref: None)
    assert sweep.claim_gone(c, types.SimpleNamespace()) is None
    assert sweep.claim_safe(c, types.SimpleNamespace()) is None


def test_sweep_reclaims_merged_pr_via_make_resolvers(monkeypatch):
    rec = tracking.WorktreeRecord(
        worktree_id="wt", branch="worktree/wt", worktree_path="/x", repo="p",
        machine="m", platform="windows", started_at="t", last_resumed_at="t",
        resume_count=0, title=None, status="active", completed_at=None,
        resources=[
            tracking.ResourceClaim(kind="pr", ref="o/r#merged", state="active"),
            tracking.ResourceClaim(kind="pr", ref="o/r#open", state="active"),
        ],
    )
    merged = {"o/r#merged": True, "o/r#open": None}
    monkeypatch.setattr(sweep, "pr_merged", lambda ref: merged.get(ref))
    g, s = sweep.make_resolvers(types.SimpleNamespace())
    flipped = tracking.sweep_abandoned_obligations(rec, gone_of=g, safe_of=s, save=False)
    assert [c.ref for c in flipped] == ["o/r#merged"]
    # pr-merge-obligation-gate defense 2: a merged PR is a clean hand-back,
    # not an involuntary reclaim -- settled `released`, never `abandoned`
    # (which stays reserved for every OTHER claim kind's crashed-but-safe
    # case; see test_obligation_sweep.py's
    # test_sweep_settles_merged_pr_claim_as_released_not_abandoned).
    assert rec.resources[0].state == "released"   # merged -> released
    assert rec.resources[1].state == "active"      # open -> spared (still owed)


def test_self_heal_abandons_only_gone_and_safe(monkeypatch):
    rec = _rec("active", "active", "at-rest")
    verdicts = {"m/p/c0": (True, True), "m/p/c1": (True, None)}
    monkeypatch.setattr(sweep, "gone_of", lambda ref: verdicts.get(ref, (None, None))[0])
    monkeypatch.setattr(sweep, "safe_of",
                        lambda claim, config: verdicts.get(claim.ref, (None, None))[1])
    healed = sweep.self_heal(rec, types.SimpleNamespace(), save=False)
    assert [c.ref for c in healed] == ["m/p/c0"]
    assert rec.resources[0].state == "abandoned"   # gone + safe
    assert rec.resources[1].state == "active"      # gone but unproven -> spared
    assert rec.resources[2].state == "at-rest"     # not active -> skipped


def test_self_heal_noop_when_nothing_qualifies(monkeypatch):
    rec = _rec("active")
    monkeypatch.setattr(sweep, "gone_of", lambda ref: None)
    monkeypatch.setattr(sweep, "safe_of", lambda claim, config: True)
    assert sweep.self_heal(rec, types.SimpleNamespace(), save=False) == []
    assert rec.resources[0].state == "active"


# ── Gitea PR merge checks (#16633) ───────────────────────────────────────────

def _gitea_config(
    api_base: str = "https://gitea.example.test",
    *,
    token_env: str = "TEST_GITEA_TOKEN",
    provider: str = "gitea",
):
    from agent_worktrees import config as cfg
    return cfg.Config(
        srcroot="/tmp/src",
        machine="worker-a",
        platform="linux",
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor="/tmp/src/demo",
                worktree_root="/tmp/src/worktrees",
                pr=cfg.PRConfig(
                    enabled=True,
                    provider=provider,
                    api_base=api_base,
                    token_env=token_env,
                ),
            ),
        },
    )


def test_gitea_pr_url_parts_parses_valid_and_rejects_invalid():
    assert sweep._gitea_pr_url_parts("https://gitea.example.test/owner/repo/pulls/123") == (
        "https", "gitea.example.test", None, "", "owner/repo", 123,
    )
    assert sweep._gitea_pr_url_parts(
        "http://gitea.example.test:3000/gitea/owner/repo/pulls/45/",
    ) == ("http", "gitea.example.test", 3000, "/gitea", "owner/repo", 45)
    assert sweep._gitea_pr_url_parts(
        tracking_claims.canonicalize_ref("pr", "https://gitea.example.test/owner/repo/pulls/9"),
    ) == ("https", "gitea.example.test", None, "", "owner/repo", 9)
    # Wrong kind, GitHub /pull/, query/fragment, userinfo, dot-segments, non-positive
    for bad in (
        "issue:https://gitea.example.test/owner/repo/pulls/9",
        "https://gitea.example.test/owner/repo/pull/9",
        "https://gitea.example.test/owner/repo/pulls/0",
        "https://gitea.example.test/owner/repo/pulls/9?tab=files",
        "https://gitea.example.test/owner/repo/pulls/9#discussion",
        "https://user:pass@gitea.example.test/owner/repo/pulls/9",
        "https://gitea.example.test/../repo/pulls/9",
        "owner/repo#9",
        "123",
    ):
        assert sweep._gitea_pr_url_parts(bad) is None


def test_gitea_pr_merged_tri_state_contract(monkeypatch):
    from agent_worktrees import providers
    from agent_worktrees.providers.base import ProviderError, PullResult

    conf = _gitea_config()
    monkeypatch.setenv("TEST_GITEA_TOKEN", "synthetic-token")
    url = "https://gitea.example.test/owner/repo/pulls/123"
    seen: list[tuple[str, int, str, str | None]] = []

    class _FakeGitea:
        name = "gitea"

        def __init__(self, result: PullResult | Exception):
            self._result = result

        def get_pull(self, repo: str, number: int, *, api_base: str = "", token: str | None = None):
            seen.append((repo, number, api_base, token))
            if isinstance(self._result, Exception):
                raise self._result
            return self._result

    # Definitively merged -> True
    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="merged", merged=True)),
    )
    assert sweep.pr_merged(url, conf) is True
    assert seen == [("owner/repo", 123, "https://gitea.example.test", "synthetic-token")]

    # Open -> None (spare)
    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="open", merged=False)),
    )
    assert sweep.pr_merged(url, conf) is None

    # Closed but unmerged -> None (spare)
    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(PullResult(number=123, state="closed", merged=False)),
    )
    assert sweep.pr_merged(url, conf) is None

    # API / network error -> None (spare, never raises)
    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: _FakeGitea(ProviderError("HTTP 500")),
    )
    assert sweep.pr_merged(url, conf) is None


def test_gitea_pr_merged_spares_unconfigured_host_and_missing_token(monkeypatch):
    from agent_worktrees import pr_config, providers

    conf = _gitea_config(api_base="https://gitea.example.test/gitea")
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda *_a, **_k: pr_config.ForeignRepoResolution(None),
    )
    monkeypatch.setattr(
        providers, "get_provider",
        lambda _name: (_ for _ in ()).throw(AssertionError("provider should not be called")),
    )
    # Different host -> spare without querying provider
    assert sweep.pr_merged("https://unconfigured.example.test/owner/repo/pulls/7", conf) is None
    # Same host but wrong base prefix -> spare without querying provider
    assert sweep.pr_merged("https://gitea.example.test/owner/repo/pulls/7", conf) is None
    # Matching host+prefix, but token missing -> spare without querying provider
    monkeypatch.delenv("TEST_GITEA_TOKEN", raising=False)
    assert sweep.pr_merged("https://gitea.example.test/gitea/owner/repo/pulls/7", conf) is None


def test_gitea_pr_merged_uses_foreign_registered_repo_binding(monkeypatch):
    from agent_worktrees import config as cfg, pr_config, providers
    from agent_worktrees.providers.base import PullResult

    github_conf = _gitea_config(api_base="", provider="github")
    foreign_repo = cfg.RepoConfig(
        anchor="/tmp/foreign",
        worktree_root="/tmp/foreign-wt",
        pr=cfg.PRConfig(
            enabled=True,
            provider="gitea",
            api_base="https://forge.example.test",
            token_env="FOREIGN_GITEA_TOKEN",
        ),
    )
    monkeypatch.setenv("FOREIGN_GITEA_TOKEN", "foreign-token")
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda _cfg, slug, **_k: pr_config.ForeignRepoResolution(foreign_repo, "foreign")
        if slug == "team/service" else pr_config.ForeignRepoResolution(None),
    )
    calls = []

    class _FakeGitea:
        def get_pull(self, repo, number, *, api_base="", token=None):
            calls.append((repo, number, api_base, token))
            return PullResult(number=number, state="merged", merged=True)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())
    assert sweep.pr_merged("https://forge.example.test/team/service/pulls/88", github_conf) is True
    assert calls == [("team/service", 88, "https://forge.example.test", "foreign-token")]


def test_claims_sweep_dry_run_and_apply_release_merged_gitea_pr(
    tmp_path, monkeypatch, capfd,
):
    import argparse
    import json
    from machine_transport import LocalExecutionContext
    import agent_worktrees.__main__ as m
    from agent_worktrees import claim_history, config as cfg, providers, record_reporting
    from agent_worktrees.providers.base import PullResult

    tdir = tmp_path / ".demo" / "worktrees"
    tdir.mkdir(parents=True)
    monkeypatch.setattr(cfg, "project_dir", lambda name=None: tmp_path / f".{name}")
    monkeypatch.setattr(cfg, "tracking_dir", lambda: tdir)
    platform = cfg.detect_platform()
    reporter = LocalExecutionContext("worker-a", "worker-a", platform, "worker-a", None)
    monkeypatch.setattr(record_reporting, "local_context", lambda *_a, **_k: reporter)
    conf = cfg.Config(
        srcroot=str(tmp_path),
        machine="worker-a",
        platform=platform,
        repo_name="demo",
        repos={
            "demo": cfg.RepoConfig(
                anchor=str(tmp_path),
                worktree_root=str(tmp_path / ".demo"),
                pr=cfg.PRConfig(
                    enabled=True,
                    provider="gitea",
                    api_base="https://gitea.example.test",
                    token_env="TEST_GITEA_TOKEN",
                ),
            ),
        },
    )
    monkeypatch.setattr(cfg, "load_config", lambda *a, **k: conf)
    monkeypatch.setenv("TEST_GITEA_TOKEN", "synthetic-token")

    merged_url = "https://gitea.example.test/owner/repo/pulls/10"
    open_url = "https://gitea.example.test/owner/repo/pulls/11"
    rec = tracking.create_new_record(
        "wt-gitea", "worktree/wt-gitea", str(tmp_path / ".demo" / "wt-gitea"), "demo",
        "worker-a", platform, tdir,
    )
    for url in (merged_url, open_url):
        tracking.add_resource_claim(
            rec,
            tracking.ResourceClaim(
                kind="pr", ref=url, created_at=tracking._now_iso(), state="active",
            ),
            save=False,
        )
    tracking.save_record(rec, tdir / "wt-gitea.yaml")

    query_counts: dict[int, int] = {}

    class _FakeGitea:
        def get_pull(self, repo, number, *, api_base="", token=None):
            query_counts[number] = query_counts.get(number, 0) + 1
            if number == 10:
                return PullResult(number=10, state="merged", merged=True)
            return PullResult(number=11, state="open", merged=False)

    monkeypatch.setattr(providers, "get_provider", lambda _name: _FakeGitea())

    # Dry-run identifies only the merged PR without mutating on-disk state.
    rc = m.cmd_claims(argparse.Namespace(target=["sweep"], apply=False, json=True))
    assert rc == 0
    dry = json.loads(capfd.readouterr().out)
    assert dry["applied"] is False and dry["count"] == 1
    assert dry["reclaimed"][0] == {
        "owner": "wt-gitea", "kind": "pr", "ref": merged_url,
    }
    assert query_counts == {10: 1, 11: 1}  # memoized across gone_of + safe_of
    still_active = tracking.load_record(tdir / "wt-gitea.yaml")
    assert [c.state for c in still_active.resources] == ["active", "active"]

    # --apply settles merged Gitea PR as released and records history note="merged".
    rc = m.cmd_claims(argparse.Namespace(target=["sweep"], apply=True, json=True))
    assert rc == 0
    applied = json.loads(capfd.readouterr().out)
    assert applied["applied"] is True and applied["count"] == 1
    updated = tracking.load_record(tdir / "wt-gitea.yaml")
    assert [c.state for c in updated.resources] == ["released", "active"]
    events = claim_history.history_for_ref(merged_url)
    assert [e["event"] for e in events] == ["released"]
    assert events[0]["note"] == "merged"

