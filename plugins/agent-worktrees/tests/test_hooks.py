"""Tests for agent_worktrees.hooks -- PR-workflow git hook guardrails."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from agent_worktrees import git_ops, hooks

AnchorAndWorktree = tuple[Path, Path]


def _git(*args: str, cwd: Path) -> str:
    return git_ops.git(*args, cwd=str(cwd)).stdout.strip()


@pytest.fixture
def anchor_and_worktree(tmp_path: Path) -> AnchorAndWorktree:
    """An anchor repo + one linked worktree on a worktree/<id> branch."""
    anchor = tmp_path / "anchor"
    git_ops.git("init", "-b", "master", str(anchor))
    _git("config", "user.email", "t@e.com", cwd=anchor)
    _git("config", "user.name", "T", cwd=anchor)
    (anchor / "f.txt").write_text("x\n")
    _git("add", "-A", cwd=anchor)
    _git("commit", "-m", "init", cwd=anchor)

    wt = tmp_path / "wt"
    git_ops.git("worktree", "add", str(wt), "-b", "worktree/wt-aaaa", cwd=str(anchor))
    return anchor, wt


class TestDetection:
    def test_in_worktree_true(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        _, wt = anchor_and_worktree
        assert hooks.in_worktree(str(wt)) is True

    def test_in_worktree_false_for_anchor(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        assert hooks.in_worktree(str(anchor)) is False


class TestConfigResolution:
    """#234 defect 3: resolve PR mode from the anchor's committed in-repo config
    with no --project / active-project context, as a bare git-hook must."""

    def test_anchor_from_worktree(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, wt = anchor_and_worktree
        resolved = hooks._anchor_from_cwd(str(wt))
        assert resolved is not None and resolved.resolve() == anchor.resolve()

    def test_pr_enabled_reads_inrepo_config(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.delenv("WORKTREE_PROJECT", raising=False)
        # No committed config -> PR mode off (fails open, not raising).
        assert hooks._pr_enabled(str(wt)) is False
        # Committed in-repo config with pr.enabled -> resolved via the anchor
        # from a worktree cwd (and from the anchor itself).
        cfg_dir = anchor / ".agent-worktrees"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.yaml").write_text("pr:\n  enabled: true\n")
        assert hooks._pr_enabled(str(wt)) is True
        assert hooks._pr_enabled(str(anchor)) is True

    def test_protected_branches_reads_committed_config_once_per_decision(
        self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from agent_worktrees import config as cfg

        anchor, wt = anchor_and_worktree
        remote = anchor.parent / "remote.git"
        git_ops.git("init", "--bare", "-b", "master", str(remote))
        _git("remote", "add", "origin", str(remote), cwd=anchor)
        config_path = anchor / cfg.CANONICAL_INREPO_CONFIG_DIR / "config.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("default_branch: master\n")
        _git("add", "-A", cwd=anchor)
        _git("commit", "-m", "config", cwd=anchor)
        _git("push", "origin", "master", cwd=anchor)
        _git("remote", "set-head", "origin", "master", cwd=anchor)
        load = cfg._load_inrepo_config
        reads: list[str] = []

        def observed(path: str) -> dict[str, Any]:
            reads.append(path)
            return load(path)

        monkeypatch.setattr(cfg, "_load_inrepo_config", observed)
        assert hooks._protected_branches(str(wt)) == ["master"]
        assert reads == [str(anchor)]
        config_path.write_text("default_branch: changed\n")
        _git("add", "-A", cwd=anchor)
        _git("commit", "-m", "changed config", cwd=anchor)
        _git("push", "origin", "master", cwd=anchor)
        config_path.write_text("default_branch: uncommitted\n")
        assert hooks._protected_branches(str(wt)) == ["changed"]
        assert reads == [str(anchor), str(anchor)]

    def test_empty_config_is_not_read_again_for_default_branch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        reads: list[str | Path] = []

        def empty(cwd: str | Path) -> dict[str, Any]:
            reads.append(cwd)
            return {}

        monkeypatch.setattr(hooks, "_inrepo", empty)
        monkeypatch.setattr(hooks, "_anchor_from_cwd", lambda cwd: None)
        monkeypatch.setattr(
            git_ops, "git",
            lambda *args, **kwargs: subprocess.CompletedProcess(args, 0, "origin/main\n", ""),
        )
        assert hooks._protected_branches("/irrelevant") == ["main"]
        assert reads == ["/irrelevant"]


class TestRegistryDefaultBranch:
    """The local pre-commit/pre-push guard must honor the SAME machine-local
    override every other PR-flow entry point (``create``/``push-changes``/
    ``create-pr``) already does -- not just the in-repo committed config,
    which can lag behind a deliberate per-machine override (e.g. pointing a
    repo at ``dev`` ahead of the repo's own in-repo config catching up)."""

    def test_falls_back_to_inrepo_when_unregistered(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, wt = anchor_and_worktree
        cfg_dir = anchor / ".agent-worktrees"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.yaml").write_text("default_branch: master\n")
        assert hooks._default_branch(str(wt)) == "master"

    def test_unconfigured_repo_falls_through_to_origin_head_not_fabricated_master(
        self, anchor_and_worktree: AnchorAndWorktree, _isolate_agent_worktrees_home: Path,
    ) -> None:
        """Regression (PR #3517 review finding): a registered repo with NO
        explicit ``default_branch`` anywhere (no machine-local, no in-repo)
        must resolve via ``origin/HEAD`` -- never the ``RepoConfig``
        dataclass's fabricated ``"master"`` fallback, which would make an
        unconfigured repo whose real default is e.g. ``main`` look like an
        explicit ``master`` override and silently disable the guard on the
        real default branch."""
        anchor, wt = anchor_and_worktree
        fake_home = _isolate_agent_worktrees_home

        # Registered (so the anchor resolves to a project name)...
        (fake_home / ".agent-worktrees" / "repos.yaml").write_text(
            "schema_version: 1\n"
            "repos:\n"
            "  proj:\n"
            "    class: worktree\n"
            f"    windows: {anchor}\n"
            f"    linux: {anchor}\n"
            f"    wsl: {anchor}\n"
        )
        # ...but with NO default_branch configured anywhere, and a real
        # remote whose HEAD is `main` (not the fixture's local `master`).
        remote = anchor.parent / "remote.git"
        git_ops.git("init", "--bare", "-b", "main", str(remote))
        _git("branch", "-m", "master", "main", cwd=anchor)
        _git("remote", "add", "origin", str(remote), cwd=anchor)
        _git("push", "origin", "main", cwd=anchor)
        _git("remote", "set-head", "origin", "main", cwd=anchor)

        assert hooks._default_branch(str(wt)) == "main"

    def test_machine_local_override_wins_over_inrepo(
        self, anchor_and_worktree: AnchorAndWorktree, _isolate_agent_worktrees_home: Path,
    ) -> None:
        anchor, wt = anchor_and_worktree
        fake_home = _isolate_agent_worktrees_home
        cfg_dir = anchor / ".agent-worktrees"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "config.yaml").write_text("default_branch: master\n")

        # Register the anchor in repos.yaml so the anchor path resolves back
        # to a project name...
        (fake_home / ".agent-worktrees" / "repos.yaml").write_text(
            "schema_version: 1\n"
            "repos:\n"
            "  proj:\n"
            "    class: worktree\n"
            f"    windows: {anchor}\n"
            f"    linux: {anchor}\n"
            f"    wsl: {anchor}\n"
        )
        # ...then a machine-local per-project override points it at `dev`,
        # exactly as ``~/.<project>/config.yaml`` does for every other
        # pr-flow consumer.
        proj_dir = fake_home / ".proj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "config.yaml").write_text(
            "repo_name: proj\n"
            "repos:\n"
            "  proj:\n"
            f"    anchor: {anchor}\n"
            "    default_branch: dev\n"
        )
        assert hooks._default_branch(str(wt)) == "dev"
        assert hooks._protected_branches(str(wt)) == ["dev"]

    def test_config_d_dropin_default_branch_honored(
        self, anchor_and_worktree: AnchorAndWorktree, _isolate_agent_worktrees_home: Path,
    ) -> None:
        """A service-contributed ``config.d`` drop-in (e.g. vault-style
        machine-local contribution) must be honored here exactly as
        ``cfg.load_config()`` honors it for every other consumer."""
        anchor, wt = anchor_and_worktree
        fake_home = _isolate_agent_worktrees_home
        (fake_home / ".agent-worktrees" / "repos.yaml").write_text(
            "schema_version: 1\n"
            "repos:\n"
            "  proj:\n"
            "    class: worktree\n"
            f"    windows: {anchor}\n"
            f"    linux: {anchor}\n"
            f"    wsl: {anchor}\n"
        )
        proj_dir = fake_home / ".proj"
        (proj_dir / "config.d").mkdir(parents=True, exist_ok=True)
        (proj_dir / "config.d" / "dropin.yaml").write_text(
            "repos:\n"
            "  proj:\n"
            "    default_branch: dev\n"
        )
        assert hooks._default_branch(str(wt)) == "dev"
        assert hooks._protected_branches(str(wt)) == ["dev"]

    def test_projects_yaml_legacy_fallback_honored(
        self, anchor_and_worktree: AnchorAndWorktree, _isolate_agent_worktrees_home: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The legacy adoption registry (``projects.yaml``) is a fallback
        ``cfg._resolve_adoption_defaults_from_registry`` also consults after
        ``repos.yaml``. NOTE: ``default_branch`` is retired from
        ``projects.yaml`` as of schema v2 (``config_migrations``'s
        ``_projects_v1_to_v2`` strips it on every load, matching its
        ``repos.yaml``-is-the-single-owner comment) -- so this fallback is
        already dead in practice via the real on-disk registry. Stub
        ``installer.read_projects_registry`` directly (bypassing that
        migration) to exercise the fallback's own logic/precedence, matching
        how ``cfg._resolve_adoption_defaults_from_registry`` still reads it."""
        anchor, wt = anchor_and_worktree
        fake_home = _isolate_agent_worktrees_home
        (fake_home / ".agent-worktrees" / "repos.yaml").write_text(
            "schema_version: 1\n"
            "repos:\n"
            "  proj:\n"
            "    class: worktree\n"
            f"    windows: {anchor}\n"
            f"    linux: {anchor}\n"
            f"    wsl: {anchor}\n"
        )
        from agent_worktrees import installer

        monkeypatch.setattr(
            installer,
            "read_projects_registry",
            lambda: {"projects": {"proj": {"default_branch": "dev"}}},
        )
        assert hooks._default_branch(str(wt)) == "dev"
    def test_blocks_default_branch_commit_in_worktree(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.setattr(hooks, "_current_branch", lambda cwd: "master")
        monkeypatch.setattr(hooks, "_default_branch", lambda cwd, **kwargs: "master")
        assert hooks._pre_commit() == 1

    def test_allows_worktree_branch_commit(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.setattr(hooks, "_default_branch", lambda cwd, **kwargs: "master")
        # Real branch is worktree/wt-aaaa -> allowed
        assert hooks._pre_commit() == 0

    def test_allows_anchor_commit_on_default(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.setattr(hooks, "_default_branch", lambda cwd, **kwargs: "master")
        # An UNREGISTERED (non-worktree-class) anchor is base-repo mode -> allowed.
        assert hooks._pre_commit() == 0

    def test_blocks_commit_on_any_configured_protected_branch(
        self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """#dev-branch-policy: a repo can protect more than one branch (e.g. a
        contribution branch that differs from the formal GitHub default)."""
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.setattr(hooks, "_inrepo", lambda cwd: {"protected_branches": ["main", "dev"]})
        monkeypatch.setattr(hooks, "_current_branch", lambda cwd: "dev")
        assert hooks._pre_commit() == 1
        monkeypatch.setattr(hooks, "_current_branch", lambda cwd: "main")
        assert hooks._pre_commit() == 1
        monkeypatch.setattr(hooks, "_current_branch", lambda cwd: "worktree/wt-aaaa")
        assert hooks._pre_commit() == 0

    def test_protected_branches_falls_back_to_default_branch(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(hooks, "_inrepo", lambda cwd: {})
        monkeypatch.setattr(hooks, "_default_branch", lambda cwd, **kwargs: "master")
        assert hooks._protected_branches("/irrelevant") == ["master"]


class TestAnchorCommitGuard:
    """The session-independent anchor guard: a worktree-class repo's ANCHOR must
    not receive direct commits (mirrors the Copilot preToolUse anchor_write_guard,
    but at git level so it fires even when the plugin's hooks don't load)."""

    @staticmethod
    def _fake_entry() -> SimpleNamespace:
        return SimpleNamespace(name="myrepo")

    def test_resolver_matches_registered_anchor(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        from agent_worktrees import repos
        resolved = str(hooks._anchor_from_cwd(str(anchor)))
        entry = repos.RepoEntry(name="myrepo", repo_class="worktree",
                                paths={repos._current_platform(): resolved})
        monkeypatch.setattr(repos, "list_repos", lambda class_filter=None: [entry])
        got = hooks._worktree_class_anchor(str(anchor))
        assert got is not None and got.name == "myrepo"

    def test_blocks_worktree_class_anchor_commit(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.delenv("ANCHOR_WRITE_GUARD", raising=False)
        monkeypatch.setattr(hooks, "_worktree_class_anchor", lambda cwd: self._fake_entry())
        from agent_worktrees import allow_edits
        monkeypatch.setattr(allow_edits, "is_active", lambda name: False)
        assert hooks._pre_commit() == 1

    def test_kill_switch_allows_anchor_commit(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.setattr(hooks, "_worktree_class_anchor", lambda cwd: self._fake_entry())
        monkeypatch.setenv("ANCHOR_WRITE_GUARD", "off")
        assert hooks._pre_commit() == 0

    def test_break_glass_allows_anchor_commit(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.delenv("ANCHOR_WRITE_GUARD", raising=False)
        monkeypatch.setattr(hooks, "_worktree_class_anchor", lambda cwd: self._fake_entry())
        from agent_worktrees import allow_edits
        monkeypatch.setattr(allow_edits, "is_active", lambda name: name == "myrepo")
        assert hooks._pre_commit() == 0

    def test_base_repo_adoption_allows_anchor_commit(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        """A worktree-class repo adopted in base-repo mode is edited in place
        (e.g. a CodeSpace's single-task checkout); its anchor is not guarded."""
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.delenv("ANCHOR_WRITE_GUARD", raising=False)
        monkeypatch.setattr(hooks, "_worktree_class_anchor", lambda cwd: self._fake_entry())
        from agent_worktrees import allow_edits, installer
        monkeypatch.setattr(allow_edits, "is_active", lambda name: False)
        monkeypatch.setattr(installer, "read_projects_registry",
                            lambda: {"projects": {"myrepo": {"base_repo": True}}})
        assert hooks._pre_commit() == 0
        monkeypatch.setattr(installer, "read_projects_registry",
                            lambda: {"projects": {"myrepo": {"base_repo": False}}})
        assert hooks._pre_commit() == 1

    def test_non_worktree_class_anchor_allowed(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.delenv("ANCHOR_WRITE_GUARD", raising=False)
        monkeypatch.setattr(hooks, "_worktree_class_anchor", lambda cwd: None)
        assert hooks._pre_commit() == 0


class TestPrePush:
    def test_allows_when_pr_push_env_set(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.setenv("AGENT_WORKTREES_PR_PUSH", "1")
        assert hooks._pre_push() == 0

    def test_blocks_worktree_push_in_pr_mode(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.delenv("AGENT_WORKTREES_PR_PUSH", raising=False)
        monkeypatch.setattr(hooks, "_pr_enabled", lambda cwd: True)
        assert hooks._pre_push() == 1

    def test_allows_when_pr_mode_disabled(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, wt = anchor_and_worktree
        monkeypatch.chdir(wt)
        monkeypatch.delenv("AGENT_WORKTREES_PR_PUSH", raising=False)
        monkeypatch.setattr(hooks, "_pr_enabled", lambda cwd: False)
        assert hooks._pre_push() == 0

    def test_allows_anchor_push(self, anchor_and_worktree: AnchorAndWorktree, monkeypatch: pytest.MonkeyPatch) -> None:
        anchor, _ = anchor_and_worktree
        monkeypatch.chdir(anchor)
        monkeypatch.delenv("AGENT_WORKTREES_PR_PUSH", raising=False)
        monkeypatch.setattr(hooks, "_pr_enabled", lambda cwd: True)
        assert hooks._pre_push() == 0


class TestAllowPrPush:
    def test_scopes_child_permission_without_changing_parent(self) -> None:
        from agent_worktrees.git_repository_environment import git_execution_env

        os.environ.pop("AGENT_WORKTREES_PR_PUSH", None)
        with hooks.allow_pr_push():
            assert git_execution_env()["AGENT_WORKTREES_PR_PUSH"] == "1"
            assert "AGENT_WORKTREES_PR_PUSH" not in os.environ
            assert hooks._pre_push() == 0
        assert "AGENT_WORKTREES_PR_PUSH" not in os.environ

    def test_restores_prior_value(self) -> None:
        from agent_worktrees.git_repository_environment import git_execution_env

        os.environ["AGENT_WORKTREES_PR_PUSH"] = "prior"
        try:
            with hooks.allow_pr_push():
                assert git_execution_env()["AGENT_WORKTREES_PR_PUSH"] == "1"
                assert os.environ["AGENT_WORKTREES_PR_PUSH"] == "prior"
            assert os.environ["AGENT_WORKTREES_PR_PUSH"] == "prior"
        finally:
            os.environ.pop("AGENT_WORKTREES_PR_PUSH", None)


class TestInstallHooks:
    def test_installs_shims(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        installed = hooks.install_hooks(anchor)
        assert set(installed) == set(hooks.HOOK_NAMES)
        hdir = hooks.hooks_dir_for(anchor)
        assert hdir is not None
        for name in hooks.HOOK_NAMES:
            shim = hdir / name
            assert shim.exists()
            text = shim.read_text()
            assert hooks._SHIM_MARKER in text
            if name == "pre-push":
                assert "agent-worktrees hook" not in text
                assert "aw_check_update" in text
                continue
            assert f"hook {name}" in text
            # The PR guard is gated on AGENT_WORKTREES_HOOKS=1 ...
            assert 'if [ "$AGENT_WORKTREES_HOOKS" = "1" ]' in text
            # ... but the preserved foreign hook (.local) runs unconditionally
            # (its invocation is NOT inside the HOOKS guard block).
            guard_idx = text.index('"$AGENT_WORKTREES_HOOKS"')
            fi_idx = text.index("\nfi\n", guard_idx)
            local_idx = text.index(f"{name}.local")
            assert local_idx > fi_idx

    def test_idempotent(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        hooks.install_hooks(anchor)
        hooks.install_hooks(anchor)  # no raise, still present
        hdir = hooks.hooks_dir_for(anchor)
        assert hdir is not None
        assert (hdir / "pre-commit").exists()

    def test_refreshes_legacy_managed_shim_without_replacing_local_hook(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        hdir = hooks.hooks_dir_for(anchor)
        assert hdir is not None
        hdir.mkdir(parents=True, exist_ok=True)
        target = hdir / "pre-push"
        target.write_text(
            "#!/bin/sh\n"
            f"# {hooks._SHIM_MARKER} -- managed; do not edit.\n"
            'if [ "$AGENT_WORKTREES_HOOKS" = "1" ]; then\n'
            '  agent-worktrees hook pre-push "$@" || exit $?\n'
            "fi\n"
            'if [ -x "$(dirname "$0")/pre-push.local" ]; then\n'
            '  exec "$(dirname "$0")/pre-push.local" "$@"\n'
            "fi\nexit 0\n",
            encoding="utf-8",
        )
        local = hdir / "pre-push.local"
        local.write_bytes(b"#!/bin/sh\nexit 53\n")
        hooks.install_hooks(anchor)
        assert target.read_text() == hooks._pre_push_shim(anchor)
        assert local.read_bytes() == b"#!/bin/sh\nexit 53\n"

    def test_preserves_foreign_hook(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        hdir = hooks.hooks_dir_for(anchor)
        assert hdir is not None
        hdir.mkdir(parents=True, exist_ok=True)
        (hdir / "pre-commit").write_text("#!/bin/sh\necho custom\n")
        hooks.install_hooks(anchor)
        # Foreign hook preserved as .local, our shim now primary
        assert (hdir / "pre-commit.local").exists()
        assert "custom" in (hdir / "pre-commit.local").read_text()
        assert hooks._SHIM_MARKER in (hdir / "pre-commit").read_text()


class TestHooksPathReconciliation:
    """core.hooksPath cleanup is an adopt (mutation) concern; detection is
    read-only for install/update warn (Phase 6, effort declarative-worktree-launch)."""

    def test_stale_none_when_unset(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        assert hooks.stale_hooks_path(anchor) is None

    def test_stale_detected_when_shadowing(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        _git("config", "core.hooksPath", "tools/hooks", cwd=anchor)
        assert hooks.stale_hooks_path(anchor) == "tools/hooks"

    def test_not_stale_when_points_at_managed_dir(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        managed = hooks.hooks_dir_for(anchor)
        _git("config", "core.hooksPath", str(managed), cwd=anchor)
        assert hooks.stale_hooks_path(anchor) is None

    def test_clear_unsets_and_returns_value(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        _git("config", "core.hooksPath", "tools/hooks", cwd=anchor)
        assert hooks.clear_stale_hooks_path(anchor) == "tools/hooks"
        # Now unset -> git honors .git/hooks again, nothing left to clear.
        assert hooks._local_hooks_path(anchor) is None
        assert hooks.clear_stale_hooks_path(anchor) is None

    def test_clear_noop_when_nothing_stale(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        assert hooks.clear_stale_hooks_path(anchor) is None

    def test_hook_health_fresh_then_armed_then_stale(self, anchor_and_worktree: AnchorAndWorktree) -> None:
        anchor, _ = anchor_and_worktree
        # Fresh: no shims, no stale hooksPath.
        assert hooks.hook_health(anchor) == (False, None)
        # Armed: shims present.
        hooks.install_hooks(anchor)
        assert hooks.hook_health(anchor) == (True, None)
        # A shadowing core.hooksPath is reported even with shims present.
        _git("config", "core.hooksPath", "tools/hooks", cwd=anchor)
        present, stale = hooks.hook_health(anchor)
        assert present is True
        assert stale == "tools/hooks"
