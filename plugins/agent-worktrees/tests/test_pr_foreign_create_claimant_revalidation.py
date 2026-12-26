"""Pre-create claimant revalidation for ``pr_foreign_create.create_foreign_pr_from_branch``."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

import pytest

from agent_worktrees import config as cfg
from agent_worktrees import pr_config, pr_foreign_checks, pr_foreign_create, tracking
from agent_worktrees.pr_publication_config import PublicationChecksConfig
from agent_worktrees.providers import base as providers


class _FakePull:
    def __init__(self, *, url: str, number: int, state: str = "open") -> None:
        self.url = url
        self.number = number
        self.state = state
        self.label_error = ""
        self.base_ref = "dev"
        self.draft: bool | None = False


class _FakeProvider:
    name = "github"

    def __init__(
        self,
        result: _FakePull | None = None,
        error: Exception | None = None,
        existing: _FakePull | None = None,
    ) -> None:
        self._result = result
        self._error = error
        self._existing = existing
        self.calls: list[tuple[providers.PRScope, Any]] = []
        self.find_calls: list[tuple[str, str, str, Any]] = []

    def find_pull_by_head(
        self, repo: str, head: str, *, api_base: str = "", token: Any = None,
    ) -> _FakePull | None:
        self.find_calls.append((repo, head, api_base, token))
        return self._existing

    def create_pull(self, scope: providers.PRScope, *, token: Any = None) -> _FakePull:
        self.calls.append((scope, token))
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


@pytest.fixture
def _tracking_setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_d)
    worktree_id = "caller-wt-20261226-aaaa"
    tracking.create_new_record(
        worktree_id, f"worktree/{worktree_id}", str(tmp_path / "caller"),
        "caller-repo", "test", "linux", tracking_d,
    )
    return tracking_d, worktree_id


def _config(worktree_repo: str = "caller-repo") -> cfg.Config:
    return cfg.Config(
        srcroot="/tmp", machine="test", platform="linux",
        repo_name=worktree_repo,
        repos={worktree_repo: cfg.RepoConfig(
            anchor="/tmp/anchor", worktree_root="/tmp/wt",
            default_branch="master", remote="origin",
            pr=cfg.PRConfig(enabled=True, provider="github"),
        )},
    )


def _foreign_resolution(
    *,
    provider: str = "github",
    publication_checks: PublicationChecksConfig | None = None,
    source_attribution: bool | Literal["codename"] = "codename",
) -> pr_config.ForeignRepoResolution:
    repo_cfg = cfg.RepoConfig(
        anchor="/tmp/other-anchor", worktree_root="/tmp/other-wt",
        default_branch="dev", remote="origin",
        pr=cfg.PRConfig(
            enabled=True, provider=provider,
            source_attribution=source_attribution,
            source_attribution_configured=True,
            publication_checks=publication_checks,
        ),
    )
    return pr_config.ForeignRepoResolution(
        repo_cfg, "owner/other-repo", same_as_active=False,
    )


@pytest.mark.parametrize(
    ("new_status", "kind", "reaped_at", "expected_fragment"),
    [
        ("finalizing", "session", None, "finalizing"),
        ("orphaned", "session", None, "orphaned"),
        ("archived", "session", None, "archived"),
        ("completed", "bridge", None, "completed"),
        ("active", "session", "2026-12-26T00:00:00", "retired/reaped"),
        ("finalized", "session", "2026-12-26T00:00:00", "retired/reaped"),
    ],
)
def test_refuses_qualified_create_when_claimant_becomes_ineligible_during_qualification(
    monkeypatch: pytest.MonkeyPatch,
    _tracking_setup: tuple[Path, str],
    new_status: tracking.WorktreeStatus,
    kind: tracking.WorktreeKind,
    reaped_at: str | None,
    expected_fragment: str,
) -> None:
    tracking_d, wid = _tracking_setup
    resolution = _foreign_resolution(
        provider="azure-devops", publication_checks=PublicationChecksConfig(),
    )
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/77", number=77))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    def qualify_with_transition(*args: Any, **kwargs: Any) -> dict[str, Any]:
        rec = tracking.load_record(tracking_d / f"{wid}.yaml")
        rec.kind = kind
        rec.status = new_status
        rec.reaped_at = reaped_at
        tracking.save_record(rec)
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", qualify_with_transition)
    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert expected_fragment in result["error"]
    assert "pr_opened" not in result
    assert "publication_state" not in result
    assert backend.calls == []


def test_refuses_qualified_create_when_claimant_disappears_or_changes_incarnation(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    tracking_d, wid = _tracking_setup
    resolution = _foreign_resolution(publication_checks=PublicationChecksConfig())
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/78", number=78))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    def mutate_incarnation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        rec_path = tracking_d / f"{wid}.yaml"
        rec_path.unlink()
        tracking.create_new_record(
            wid, f"worktree/{wid}", str(tracking_d.parent / "caller"),
            "caller-repo", "test", "linux", tracking_d,
        )
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", mutate_incarnation)
    res_inc = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert "incarnation changed" in res_inc["error"]
    assert backend.calls == []

    def mutate_identity(*args: Any, **kwargs: Any) -> dict[str, Any]:
        rec = tracking.load_record(tracking_d / f"{wid}.yaml")
        rec.branch = "worktree/mutated-branch"
        tracking.save_record(rec)
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", mutate_identity)
    res_id = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert "identity changed" in res_id["error"]
    assert backend.calls == []

    def delete_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        (tracking_d / f"{wid}.yaml").unlink()
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", delete_record)
    res_del = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert "no longer has a tracking record" in res_del["error"]
    assert backend.calls == []


def test_refuses_qualified_create_when_claimant_record_is_missing_at_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_d)
    resolution = _foreign_resolution(
        publication_checks=PublicationChecksConfig(), source_attribution=False,
    )
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/83", number=83))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)
    monkeypatch.setattr(pr_foreign_checks, "qualify", lambda *a, **k: {"ok": True, "head": "a" * 40})

    result = pr_foreign_create.create_foreign_pr_from_branch(
        "missing-claimant", _config(), target_repo="owner/other-repo", from_branch="topic",
        title="fix", source_workspace="source", expected_head="a" * 40,
    )
    assert "had no tracking record at entry" in result["error"]
    assert "publication_state" not in result
    assert backend.calls == []


def test_refuses_qualified_create_when_record_appears_during_qualification_after_missing_entry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_d)
    resolution = _foreign_resolution(
        publication_checks=PublicationChecksConfig(), source_attribution=False,
    )
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/86", number=86))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    wid = "appeared-mid-qualify"

    def materialize_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        tracking.create_new_record(
            wid, f"worktree/{wid}", str(tmp_path / "appeared"),
            "caller-repo", "test", "linux", tracking_d,
        )
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", materialize_record)
    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        attribution=False, source_workspace="source", expected_head="a" * 40,
    )
    assert "had no tracking record at entry" in result["error"]
    assert "publication_state" not in result
    assert backend.calls == []


def test_unchanged_non_reaped_finalized_claimant_opens_foreign_pr_and_reopens(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    tracking_d, wid = _tracking_setup
    rec_path = tracking_d / f"{wid}.yaml"
    rec = tracking.load_record(rec_path)
    rec.status = "finalized"
    rec.reaped_at = None
    tracking.save_record(rec, rec_path)

    resolution = _foreign_resolution()
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/87", number=87))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="follow-up",
    )
    assert result["pr_opened"] is True
    assert result["claimed"] is True
    assert result["number"] == 87
    assert len(backend.calls) == 1
    reopened = tracking.load_record(rec_path)
    assert reopened.status == "active"
    assert any(c.ref == "https://forge.invalid/87" and c.kind == "pr" for c in reopened.resources)


def test_pre_create_revalidation_resolves_reporting_context_before_acquiring_record_lock(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    from agent_worktrees import record_reporting

    tracking_d = tmp_path / "tracking"
    tracking_d.mkdir()
    monkeypatch.setattr(cfg, "tracking_dir", lambda name=None: tracking_d)
    resolution = _foreign_resolution(source_attribution=False)
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)

    wid = "absent-at-entry-then-created"
    in_pre_create_phase = False
    lock_held = False
    unlocked_pre_create_calls = 0
    locked_pre_create_calls = 0
    real_lock = tracking._RecordLock
    real_local_context = record_reporting.local_context

    class _LockSpy:
        def __init__(self, path: Path, *args: Any, **kwargs: Any) -> None:
            self._inner = real_lock(path, *args, **kwargs)

        def __enter__(self) -> _LockSpy:
            nonlocal lock_held
            self._inner.__enter__()
            lock_held = True
            return self

        def __exit__(self, *exc: Any) -> Any:
            nonlocal lock_held
            lock_held = False
            return self._inner.__exit__(*exc)

    def _guarded_local_context(path: Path, repository: str) -> Any:
        nonlocal unlocked_pre_create_calls, locked_pre_create_calls
        if in_pre_create_phase:
            if lock_held:
                locked_pre_create_calls += 1
            else:
                unlocked_pre_create_calls += 1
        return real_local_context(path, repository)

    monkeypatch.setattr(tracking, "_RecordLock", _LockSpy)
    monkeypatch.setattr(record_reporting, "local_context", _guarded_local_context)

    class _CreatingLookupProvider(_FakeProvider):
        def find_pull_by_head(
            self, repo: str, head: str, *, api_base: str = "", token: Any = None,
        ) -> _FakePull | None:
            nonlocal in_pre_create_phase
            tracking.create_new_record(
                wid, f"worktree/{wid}", str(tmp_path / "late"),
                "caller-repo", "test", "linux", tracking_d,
            )
            in_pre_create_phase = True
            return super().find_pull_by_head(repo, head, api_base=api_base, token=token)

        def create_pull(self, scope: providers.PRScope, *, token: Any = None) -> _FakePull:
            nonlocal in_pre_create_phase
            in_pre_create_phase = False
            return super().create_pull(scope, token=token)

    backend = _CreatingLookupProvider(result=_FakePull(url="https://forge.invalid/88", number=88))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        attribution=False,
    )
    assert result["pr_opened"] is True
    assert result["claimed"] is True
    assert unlocked_pre_create_calls == 1
    assert locked_pre_create_calls == 0


def test_qualified_create_revalidates_under_short_lock_and_releases_before_provider_call(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    _, wid = _tracking_setup
    resolution = _foreign_resolution(publication_checks=PublicationChecksConfig())
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)

    events: list[str] = []
    active_locks = 0
    real_lock = tracking._RecordLock

    class _TrackedLock:
        def __init__(self, path: Path, *args: Any, **kwargs: Any) -> None:
            self._inner = real_lock(path, *args, **kwargs)
            self._require_sidecar = kwargs.get("require_sidecar")

        def __enter__(self) -> _TrackedLock:
            nonlocal active_locks
            self._inner.__enter__()
            active_locks += 1
            events.append(f"lock-enter:sidecar={self._require_sidecar}")
            return self

        def __exit__(self, *exc: Any) -> Any:
            nonlocal active_locks
            active_locks -= 1
            events.append("lock-exit")
            return self._inner.__exit__(*exc)

    monkeypatch.setattr(tracking, "_RecordLock", _TrackedLock)

    class _ObservingProvider(_FakeProvider):
        def create_pull(self, scope: providers.PRScope, *, token: Any = None) -> _FakePull:
            assert active_locks == 0, "local record lock must never be held across provider create"
            events.append("provider-create")
            return super().create_pull(scope, token=token)

    backend = _ObservingProvider(result=_FakePull(url="https://forge.invalid/79", number=79))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)
    monkeypatch.setattr(pr_foreign_checks, "qualify", lambda *a, **k: {"ok": True, "head": "a" * 40})
    monkeypatch.setattr(
        pr_foreign_checks, "after_create",
        lambda evidence, *a, **k: {**evidence, "outcome": "verified-after-create"},
    )

    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert result["pr_opened"] is True
    assert result["claimed"] is True
    assert result["number"] == 79
    assert active_locks == 0
    assert events[:4] == [
        "lock-enter:sidecar=True",
        "lock-exit",
        "provider-create",
        "lock-enter:sidecar=True",
    ]
    assert events[-1] == "lock-exit"


def test_post_create_freeze_race_retains_numbered_pr_without_replaying_create(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    """If the claimant freezes AFTER pre-create revalidation releases its short
    lock and while provider.create_pull is in flight, the separate guarded
    post-create contract preserves the numbered PR identity and reports
    claimed=False without replaying provider create."""
    tracking_d, wid = _tracking_setup
    resolution = _foreign_resolution(publication_checks=PublicationChecksConfig())
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)

    class _RacingProvider(_FakeProvider):
        def create_pull(self, scope: providers.PRScope, *, token: Any = None) -> _FakePull:
            rec = tracking.load_record(tracking_d / f"{wid}.yaml")
            rec.status = "finalizing"
            tracking.save_record(rec)
            return super().create_pull(scope, token=token)

    backend = _RacingProvider(result=_FakePull(url="https://forge.invalid/80", number=80))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)
    monkeypatch.setattr(pr_foreign_checks, "qualify", lambda *a, **k: {"ok": True, "head": "a" * 40})
    monkeypatch.setattr(
        pr_foreign_checks, "after_create",
        lambda evidence, *a, **k: {**evidence, "outcome": "verified-after-create"},
    )

    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert len(backend.calls) == 1
    assert result["pr_opened"] is True
    assert result["number"] == 80
    assert result["url"] == "https://forge.invalid/80"
    assert result["claimed"] is False
    assert "frozen" in result["claim_warning"]


def test_reuse_is_preserved_even_if_claimant_started_finalizing(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    tracking_d, wid = _tracking_setup
    rec = tracking.load_record(tracking_d / f"{wid}.yaml")
    rec.status = "finalizing"
    tracking.save_record(rec)
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda config, slug: _foreign_resolution(),
    )
    existing_pull = _FakePull(url="https://example/pr/81", number=81, state="open")
    backend = _FakeProvider(existing=existing_pull)
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
    )
    assert result["reused"] is True
    assert result["number"] == 81
    assert result["claimed"] is False
    assert backend.calls == []


def test_refuses_when_claimant_record_lock_times_out_before_create(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    _, wid = _tracking_setup
    monkeypatch.setattr(
        pr_config, "resolve_repo_config_for_slug",
        lambda config, slug: _foreign_resolution(),
    )
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/82", number=82))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    class _BusyLock:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        def __enter__(self) -> _BusyLock:
            raise TimeoutError("sidecar busy")

        def __exit__(self, *exc: Any) -> Literal[False]:
            return False

    monkeypatch.setattr(tracking, "_RecordLock", _BusyLock)
    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
    )
    assert "busy" in result["error"]
    assert "publication_state" not in result
    assert backend.calls == []


def test_refuses_nonce_free_legacy_claimant_replaced_with_different_started_at(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    tracking_d, wid = _tracking_setup
    rec_path = tracking_d / f"{wid}.yaml"
    rec = tracking.load_record(rec_path)
    rec.creation_nonce = ""
    rec.started_at = "2026-12-25T00:00:00"
    rec_path.unlink()
    tracking.save_record(rec, rec_path)

    resolution = _foreign_resolution(
        publication_checks=PublicationChecksConfig(), source_attribution=False,
    )
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/84", number=84))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    def replace_legacy_incarnation(*args: Any, **kwargs: Any) -> dict[str, Any]:
        replacement = tracking.load_record(rec_path)
        replacement.started_at = "2026-12-26T00:00:00"
        rec_path.unlink()
        tracking.save_record(replacement, rec_path)
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", replace_legacy_incarnation)
    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        attribution=False, source_workspace="source", expected_head="a" * 40,
    )
    assert "incarnation changed" in result["error"]
    assert "publication_state" not in result
    assert backend.calls == []


def test_refuses_when_claimant_record_becomes_malformed_with_overflow_during_qualification(
    monkeypatch: pytest.MonkeyPatch, _tracking_setup: tuple[Path, str],
) -> None:
    tracking_d, wid = _tracking_setup
    rec_path = tracking_d / f"{wid}.yaml"
    resolution = _foreign_resolution(publication_checks=PublicationChecksConfig())
    monkeypatch.setattr(pr_config, "resolve_repo_config_for_slug", lambda *_: resolution)
    backend = _FakeProvider(result=_FakePull(url="https://forge.invalid/85", number=85))
    monkeypatch.setattr(providers, "get_provider", lambda *_: backend)
    monkeypatch.setattr(providers, "account_token_for_slug", lambda *_: None)

    def corrupt_record(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raw = rec_path.read_text(encoding="utf-8")
        rec_path.write_text(
            raw.replace("resume_count: 0", "resume_count: .inf"),
            encoding="utf-8",
        )
        return {"ok": True, "head": "a" * 40}

    monkeypatch.setattr(pr_foreign_checks, "qualify", corrupt_record)
    result = pr_foreign_create.create_foreign_pr_from_branch(
        wid, _config(), target_repo="owner/other-repo", from_branch="topic", title="fix",
        source_workspace="source", expected_head="a" * 40,
    )
    assert "could not be verified before PR creation" in result["error"]
    assert "publication_state" not in result
    assert backend.calls == []
