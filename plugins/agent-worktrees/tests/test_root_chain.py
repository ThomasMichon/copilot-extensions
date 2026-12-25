"""Tests for root-chain resolution (effort ``pr-attribution-codenames``,
root-chain-capture slice): walking a worktree's ``owner_ref`` chain to its
ROOT ancestor and resolving that root's own public-safe codename, plus the
PR-marker composition helpers that fold it into the ``codename`` marker.
"""

from __future__ import annotations

import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from machine_transport import resolve_local_execution_context

from agent_worktrees import config as cfg, root_chain, tracking
from agent_worktrees.codename_config import CodenameConfig


@pytest.fixture(autouse=True)
def _clear_project_configs() -> Iterator[None]:
    """Reset the per-project config registry ``_seed`` populates, so one
    test's registered projects never leak into the next."""
    _PROJECT_CONFIGS.clear()
    yield
    _PROJECT_CONFIGS.clear()


@pytest.fixture(autouse=True)
def _no_identity_key_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force "no identity key configured" for every test in this module
    unless it explicitly overrides ``identity_marker.load_identity_key``
    itself. Without this, a test run on a machine that already has a real
    OneDrive-rooted (or env-var-overridden) identity key provisioned would
    non-deterministically gain an ``enc=`` field these marker-composition
    tests don't expect -- the whole point of
    ``TestIdentityMarkerIntegration`` below is to test that field
    deliberately, with its own explicit key.
    """
    monkeypatch.setattr(
        "agent_worktrees.identity_marker.load_identity_key", lambda: None,
    )


def _cfg(machine: str = "anomalous-potato", *, source_attribution_configured: bool = False,
         pr_enabled: bool = True, wordlist_path: str = "",
         wordlist_path_configured: bool = False) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        machine=machine,
        default_repo=types.SimpleNamespace(
            anchor="/anchor",
            codename=CodenameConfig(
                wordlist_path=wordlist_path,
                wordlist_path_configured=wordlist_path_configured,
            ),
            pr=types.SimpleNamespace(
                enabled=pr_enabled,
                source_attribution_configured=source_attribution_configured,
            ),
        ),
    )


#: Project-name -> config registered by ``_seed`` calls THIS test. Looked up
#: by the patched ``load_config``/``load_project_config`` below so multiple
#: ``_seed`` calls for DIFFERENT projects in the same test each keep their
#: own config, rather than the last call's config silently winning for
#: every project (each real project's config is independent on disk).
_PROJECT_CONFIGS: dict[str, types.SimpleNamespace] = {}


def _seed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, project: str, wt_id: str, *,
          machine: str = "anomalous-potato", owner_ref: str | None = None,
          codename: str | None = None, codename_source: str | None = None,
          config: types.SimpleNamespace | None = None) -> tracking.WorktreeRecord:
    _PROJECT_CONFIGS[project] = config or _cfg(machine)
    monkeypatch.setattr(
        "agent_worktrees.config.load_config",
        lambda *a, **k: _PROJECT_CONFIGS.get(project, _cfg(machine)),
    )
    monkeypatch.setattr(
        "agent_worktrees.config.load_project_config",
        lambda name, **k: _PROJECT_CONFIGS.get(name, _cfg(machine)),
    )
    monkeypatch.setattr("agent_worktrees.config.project_dir",
                        lambda name=None: tmp_path / f".{name}")
    monkeypatch.setattr("agent_worktrees.config.tracking_dir",
                        lambda name=None: tmp_path / f".{name}" / "worktrees")
    monkeypatch.setattr(
        "agent_worktrees.record_reporting.current_context",
        lambda name: resolve_local_execution_context(
            {}, hostname=_PROJECT_CONFIGS.get(name, _cfg(machine)).machine, environment="linux",
        ),
    )
    wdir = tmp_path / "trees" / wt_id
    wdir.mkdir(parents=True, exist_ok=True)
    tdir = tmp_path / f".{project}" / "worktrees"
    tdir.mkdir(parents=True, exist_ok=True)
    tracking.create_new_record(
        wt_id, f"worktree/{wt_id}", str(wdir), project, machine, "wsl", tdir,
        owner_ref=owner_ref, codename=codename, codename_source=codename_source,
    )
    return tracking.load_record(tdir / f"{wt_id}.yaml")


class TestResolveRootCodename:
    def test_no_owner_ref_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        rec = _seed(tmp_path, monkeypatch, "ext", "wt-child")
        assert root_chain.resolve_root_codename(rec, project="ext") is None

    def test_single_hop_returns_parent_codename(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )

    def test_multi_hop_walks_to_the_true_root(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "mid-repo", "wt-mid",
              owner_ref="anomalous-potato/harness/wt-root#s1")
        grandchild = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/mid-repo/wt-mid#s2",
        )
        assert root_chain.resolve_root_codename(grandchild, project="ext") == (
            "amber-thicket"
        )

    def test_cross_machine_owner_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            machine="anomalous-potato",
            owner_ref="emancipation-cube/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_missing_owner_record_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-ghost#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_mismatched_embedded_worktree_id_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # `tracking.load_record` trusts the YAML's content as-is -- a
        # corrupted/hand-edited `wt-root.yaml` could claim a DIFFERENT
        # (even path-traversing) `worktree_id` than its own filename. That
        # forged identity must never be trusted; fail closed instead of
        # letting it flow into subsequent hop fingerprints/write paths or
        # attribute the wrong root.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        root_dir = tmp_path / ".harness" / "worktrees"
        corrupted = tracking.load_record(root_dir / "wt-root.yaml")
        corrupted.worktree_id = "wt-forged"
        tracking.save_record(corrupted, root_dir / "wt-root.yaml")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_cyclic_owner_graph_returns_none(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Seed A -> owner B, then rewrite B -> owner A (a corrupted/hand-
        # edited cycle); the walk must refuse to loop forever.
        _seed(tmp_path, monkeypatch, "harness", "wt-a",
              owner_ref="anomalous-potato/ext/wt-b#s1")
        b = _seed(tmp_path, monkeypatch, "ext", "wt-b",
                  owner_ref="anomalous-potato/harness/wt-a#s2")
        assert root_chain.resolve_root_codename(b, project="ext") is None

    def test_path_traversal_in_owner_ref_worktree_id_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A hand-edited/corrupted owner_ref embedding a path separator in
        # the worktree-id component must never be joined into a real path.
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/../../secret#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_path_traversal_in_owner_ref_project_is_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Same, but the traversal attempt is in the PROJECT component --
        # must not get a chance to evaluate a codename under the wrong
        # project's provenance policy.
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/../secret/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_chain_of_exactly_the_cap_depth_resolves(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A chain of exactly _MAX_CHAIN_DEPTH ancestors is the documented
        # boundary and must still resolve -- only a STRICTLY longer chain
        # is rejected.
        depth = root_chain._MAX_CHAIN_DEPTH
        _seed(tmp_path, monkeypatch, "p0", "wt-0",
              codename="amber-thicket", codename_source="built-in")
        leaf = None
        for i in range(1, depth + 1):
            owner_ref = f"anomalous-potato/p{i - 1}/wt-{i - 1}#s{i}"
            leaf = _seed(tmp_path, monkeypatch, f"p{i}", f"wt-{i}", owner_ref=owner_ref)
        assert leaf is not None
        assert root_chain.resolve_root_codename(leaf, project=f"p{depth}") == (
            "amber-thicket"
        )

    def test_chain_exceeding_the_cap_depth_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        depth = root_chain._MAX_CHAIN_DEPTH + 1
        _seed(tmp_path, monkeypatch, "p0", "wt-0",
              codename="amber-thicket", codename_source="built-in")
        leaf = None
        for i in range(1, depth + 1):
            owner_ref = f"anomalous-potato/p{i - 1}/wt-{i - 1}#s{i}"
            leaf = _seed(tmp_path, monkeypatch, f"p{i}", f"wt-{i}", owner_ref=owner_ref)
        assert leaf is not None
        assert root_chain.resolve_root_codename(leaf, project=f"p{depth}") is None

    def test_root_missing_codename_is_backfilled_when_ensure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root = _seed(tmp_path, monkeypatch, "harness", "wt-root")
        assert root.codename is None
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        result = root_chain.resolve_root_codename(child, project="ext")
        assert isinstance(result, str) and result

        # Persisted on the root's own record, not just returned.
        root_after = tracking.load_record(
            tmp_path / ".harness" / "worktrees" / "wt-root.yaml"
        )
        assert root_after.codename == result

    def test_root_missing_codename_not_backfilled_when_ensure_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(
            child, project="ext", ensure=False,
        ) is None

    def test_root_unsafe_provenance_is_not_published(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A "custom" codename_source under an implicit (unconfigured)
        # source_attribution is never safe to publish (the same
        # provenance gate `may_publish_codename` enforces for the
        # PRIMARY codename) -- must apply identically to the root field.
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="harbor-lattice", codename_source="custom",
            config=_cfg(source_attribution_configured=False),
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_root_custom_provenance_published_when_explicitly_configured(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="harbor-lattice", codename_source="custom",
            config=_cfg(source_attribution_configured=True),
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "harbor-lattice"
        )

    def test_never_returns_the_callers_own_codename(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A root worktree (no owner_ref at all) has no chain to annotate --
        # even if it carries its own codename, it must never be echoed back
        # as its own "root".
        rec = _seed(tmp_path, monkeypatch, "ext", "wt-root",
                    codename="amber-thicket", codename_source="built-in")
        assert root_chain.resolve_root_codename(rec, project="ext") is None

    def test_frozen_decision_survives_a_later_config_change_to_withhold(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="harbor-lattice", codename_source="custom",
            config=_cfg(source_attribution_configured=True),
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "harbor-lattice"
        )
        # The root repo later tightens its config -- the ALREADY-FROZEN
        # decision for this worktree must not retroactively hide the
        # codename it already published.
        _PROJECT_CONFIGS["harness"] = _cfg(source_attribution_configured=False)
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "harbor-lattice"
        )

    def test_frozen_decision_survives_a_later_config_change_to_permit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="harbor-lattice", codename_source="custom",
            config=_cfg(source_attribution_configured=False),
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None
        # The root repo later opts in -- the ALREADY-FROZEN "withheld"
        # decision for this worktree must not retroactively expose it.
        _PROJECT_CONFIGS["harness"] = _cfg(source_attribution_configured=True)
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_owner_ref_handoff_invalidates_the_freeze(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A worktree claim handoff rewrites owner_ref (claim_handoffs.py) --
        # the frozen decision bound to the OLD owner_ref must not survive
        # it; a new one is computed and frozen against the NEW owner_ref.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "other-harness", "wt-other-root",
              codename="cobalt-ember", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        # Simulate a handoff: the record's owner_ref is reassigned.
        tdir = tmp_path / ".ext" / "worktrees"
        rec = tracking.load_record(tdir / "wt-child.yaml")
        rec.owner_ref = "anomalous-potato/other-harness/wt-other-root#s2"
        tracking.save_record(rec, tdir / "wt-child.yaml")
        assert root_chain.resolve_root_codename(rec, project="ext") == (
            "cobalt-ember"
        )

    def test_intermediate_hop_handoff_invalidates_the_freeze(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # child -> mid -> root-A initially; a handoff rewrites MID's own
        # owner_ref (not the leaf's) to point at a DIFFERENT root-B. The
        # leaf's own (owner_ref, creation_nonce) is unchanged, so a
        # leaf-only freeze would incorrectly keep returning root-A forever
        # -- the freeze must be bound to the WHOLE chain's fingerprint.
        _seed(tmp_path, monkeypatch, "harness-a", "wt-root-a",
              codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "harness-b", "wt-root-b",
              codename="cobalt-ember", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "mid-repo", "wt-mid",
              owner_ref="anomalous-potato/harness-a/wt-root-a#s1")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/mid-repo/wt-mid#s2",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        # Simulate a handoff at the INTERMEDIATE hop only -- the leaf
        # (child)'s own record is untouched.
        mid_dir = tmp_path / ".mid-repo" / "worktrees"
        mid = tracking.load_record(mid_dir / "wt-mid.yaml")
        mid.owner_ref = "anomalous-potato/harness-b/wt-root-b#s3"
        tracking.save_record(mid, mid_dir / "wt-mid.yaml")
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "cobalt-ember"
        )

    def test_mid_computation_handoff_retries_against_the_new_chain(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A claim handoff can rewrite an ancestor's owner_ref under its OWN
        # record lock, at any moment -- including between the pre-lock walk
        # and the actual freeze write, which this freeze lock (scoped only
        # to the LEAF's own sidecar) cannot itself prevent. Simulate that
        # race happening DURING the publish-safety computation itself: the
        # freeze must revalidate and retry against the NEW chain, never
        # persist the stale snapshot.
        _seed(tmp_path, monkeypatch, "harness-a", "wt-root-a",
              codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "harness-b", "wt-root-b",
              codename="cobalt-ember", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "mid-repo", "wt-mid",
              owner_ref="anomalous-potato/harness-a/wt-root-a#s1")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/mid-repo/wt-mid#s2",
        )
        mid_dir = tmp_path / ".mid-repo" / "worktrees"
        real_load_root_config = root_chain._load_root_config
        call_count = {"n": 0}

        def _racing_load_root_config(root_project: str | None) -> Any:
            call_count["n"] += 1
            if call_count["n"] == 1:
                # The FIRST publish-gate config load for root-A races
                # against a handoff that retargets the intermediate hop.
                mid = tracking.load_record(mid_dir / "wt-mid.yaml")
                mid.owner_ref = "anomalous-potato/harness-b/wt-root-b#s3"
                tracking.save_record(mid, mid_dir / "wt-mid.yaml")
            return real_load_root_config(root_project)

        monkeypatch.setattr(
            root_chain, "_load_root_config", _racing_load_root_config,
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "cobalt-ember"
        )
        # The frozen decision reflects the FINAL (post-handoff) chain, not
        # the stale pre-race one.
        sidecar = tmp_path / ".ext" / "worktrees" / "wt-child.root-attribution.json"
        assert "cobalt-ember" in sidecar.read_text()

    def test_root_config_load_failure_fails_closed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A transient failure to load the root's own config must NEVER be
        # treated as the implicit "codename" default -- that would let an
        # ALREADY-ASSIGNED built-in codename publish (and freeze) during
        # exactly the window where the root's real policy (possibly
        # `false`) can't be positively confirmed.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        monkeypatch.setattr(
            root_chain, "_load_root_config", lambda root_project: None,
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    @pytest.mark.parametrize("failed_hop", ["wt-child", "wt-root"])
    def test_failed_relocation_witness_omits_the_entire_annotation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failed_hop: str,
    ) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        original = root_chain._hop_identity

        def unavailable(
            project: str | None, record: tracking.WorktreeRecord,
        ) -> tuple[str | None, str, str, str] | None:
            if record.worktree_id == failed_hop:
                raise ValueError("relocation witness changed during inspection")
            return original(project, record)

        def forbidden(*args: object, **kwargs: object) -> None:
            pytest.fail("an unresolved witness must not re-derive attribution from live settings")

        monkeypatch.setattr(root_chain, "_hop_identity", unavailable)
        monkeypatch.setattr(root_chain, "_ensure_publishable_root_codename", forbidden)
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_root_anonymous_opt_out_blocks_publication(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A root repo that has explicitly chosen the fully anonymous
        # opt-out (source_attribution: false) must never have its codename
        # exposed via someone ELSE's marker, even if the codename itself
        # is otherwise valid and built-in (never needing the custom-
        # wordlist provenance gate at all).
        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = False
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="amber-thicket", codename_source="built-in",
            config=root_config,
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_root_raw_marker_mode_still_publishes_a_built_in_codename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A root repo in `true` (raw marker) mode already accepts full
        # exposure on its OWN PRs -- publishing a BUILT-IN codename via
        # someone else's marker is strictly less revealing, so it's
        # allowed unconditionally.
        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = True
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="amber-thicket", codename_source="built-in",
            config=root_config,
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )

    def test_root_raw_marker_mode_never_leaks_a_custom_codename(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # `true` (raw marker) is a CLOSED-CIRCUIT setting for the root's
        # own PRs -- it is not cross-repo consent to publish a CUSTOM-
        # wordlist alias (not inherently public-safe) into a DIFFERENT,
        # possibly-public child repo. Only an explicit `"codename"` mode
        # selection (with its own opt-in) may cross that boundary.
        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = True
        _seed(
            tmp_path, monkeypatch, "harness", "wt-root",
            codename="harbor-lattice", codename_source="custom",
            config=root_config,
        )
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") is None

    def test_worktree_id_reuse_invalidates_a_stale_sidecar(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A recreated worktree (same id, a fresh `creation_nonce`) must
        # never inherit a predecessor's frozen root decision from an
        # orphaned sidecar the tracking-record deletion path didn't clean
        # up -- even if it happens to land in the same wall-clock second.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "other-harness", "wt-other-root",
              codename="cobalt-ember", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        # The worktree id is reaped and recreated (a genuinely fresh
        # `creation_nonce`, regardless of timing) with a different origin,
        # but the OLD sidecar was never removed (what this invalidation
        # protects against even without explicit cleanup wiring).
        (tmp_path / ".ext" / "worktrees" / "wt-child.yaml").unlink()
        recreated = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/other-harness/wt-other-root#s9",
        )
        assert recreated.creation_nonce != child.creation_nonce
        assert root_chain.resolve_root_codename(recreated, project="ext") == (
            "cobalt-ember"
        )

    def test_legacy_record_without_creation_nonce_is_backfilled_and_freezes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overwrite_record_nonce: Callable[[Path, str | None], tracking.WorktreeRecord],
    ) -> None:
        # A record predating `creation_nonce` must NOT be permanently
        # excluded from the freeze guarantee -- that would silently reopen
        # the retroactive-exposure gap freezing exists to close for every
        # worktree that existed before this feature shipped. The nonce is
        # backfilled lazily (same first-touch pattern as the codename
        # itself) on first resolution, after which it freezes normally.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        tdir = tmp_path / ".ext" / "worktrees"
        child = overwrite_record_nonce(tdir / "wt-child.yaml", None)
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        sidecar = tdir / "wt-child.root-attribution.json"
        assert sidecar.exists()
        # The on-disk record's own nonce was backfilled too, not just an
        # in-memory copy -- a later call (even a brand-new WorktreeRecord
        # instance loaded fresh) sees the SAME nonce and the same freeze.
        reloaded = tracking.load_record(tdir / "wt-child.yaml")
        assert reloaded.creation_nonce

    def test_legacy_root_without_creation_nonce_is_backfilled_too(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overwrite_record_nonce: Callable[[Path, str | None], tracking.WorktreeRecord],
    ) -> None:
        # Backfill applies to EVERY hop touched during the walk, not just
        # the leaf -- a legacy ROOT (or any intermediate ancestor) must
        # also get a stable, persisted nonce.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        root_dir = tmp_path / ".harness" / "worktrees"
        overwrite_record_nonce(root_dir / "wt-root.yaml", None)
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        reloaded_root = tracking.load_record(root_dir / "wt-root.yaml")
        assert reloaded_root.creation_nonce
        sidecar = tmp_path / ".ext" / "worktrees" / "wt-child.root-attribution.json"
        assert sidecar.exists()

    def test_malformed_frozen_sidecar_is_never_trusted(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # A hand-edited/corrupted sidecar must never be interpolated
        # straight into the HTML marker -- an invalid value degrades to
        # "never frozen" so the normal (validated) provenance path re-runs.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        sidecar = tmp_path / ".ext" / "worktrees" / "wt-child.root-attribution.json"
        sidecar.write_text('{"root_codename": "not valid --> injected"}')
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "amber-thicket"
        )
        # The re-resolution also re-freezes a CLEAN value for next time.
        assert "amber-thicket" in sidecar.read_text()
        assert "-->" not in sidecar.read_text().replace(
            '"root_codename": "amber-thicket"', ""
        )

    def test_freeze_is_serialized_under_the_cross_process_record_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The read-check -> compute -> write must be wrapped in the shared
        # cross-process tracking lock (never a bare unlocked read-then-
        # write), so two concurrent processes can't independently derive
        # and clobber each other's decision.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        seen_paths: list[Path] = []

        class _SpyLock(tracking._RecordLock):
            def __enter__(self) -> tracking._RecordLock:
                seen_paths.append(self._yaml_path)
                return super().__enter__()

        monkeypatch.setattr(tracking, "_RecordLock", _SpyLock)
        result = root_chain.resolve_root_codename(child, project="ext")
        assert result == "amber-thicket"
        assert seen_paths == [
            tmp_path / ".ext" / "worktrees" / "wt-child.root-attribution.json"
        ]

    def test_another_processs_frozen_value_wins_over_a_racing_recompute(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Simulate another process freezing a decision WHILE this call is
        # resolving this_machine/project (before it takes the lock): the
        # in-lock re-check must return that WINNING value, never a
        # locally-computed one that lost the race.
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        sidecar = tmp_path / ".ext" / "worktrees" / "wt-child.root-attribution.json"
        real_load_config = cfg.load_config

        def _racing_load_config(*a: Any, **k: Any) -> Any:
            # Another process wins the race and freezes first, bound to
            # the SAME chain fingerprint this call will itself compute.
            import json
            walked = root_chain._walk_to_root(
                child, project="ext", this_machine="anomalous-potato",
            )
            assert walked is not None
            chain_key = root_chain._chain_identity_key(walked[2])
            sidecar.write_text(json.dumps({
                "root_codename": "winner-codename", "chain_key": chain_key,
            }))
            return real_load_config(*a, **k)

        monkeypatch.setattr(
            "agent_worktrees.config.load_config", _racing_load_config,
        )
        assert root_chain.resolve_root_codename(child, project="ext") == (
            "winner-codename"
        )

    def test_ensure_false_peek_never_freezes_a_premature_decision(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root = _seed(tmp_path, monkeypatch, "harness", "wt-root")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        assert root.codename is None
        # A diagnostic peek (ensure=False) finds nothing to publish yet --
        # must NOT lock that in.
        assert root_chain.resolve_root_codename(
            child, project="ext", ensure=False,
        ) is None
        # The REAL publish call (ensure=True, the default) must still be
        # free to backfill + resolve fresh, not inherit the peek's None.
        result = root_chain.resolve_root_codename(child, project="ext")
        assert isinstance(result, str) and result

    def test_cross_machine_owner_fails_closed_when_this_machine_unresolvable(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        monkeypatch.setattr(
            "agent_worktrees.config.load_config",
            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("unresolvable")),
        )
        assert root_chain.resolve_root_codename(
            child, project="ext", this_machine=None,
        ) is None


class TestOriginIdentity:
    def test_root_config_without_default_is_omitted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_worktrees.origin_identity import resolve_origin_identity

        _seed(tmp_path, monkeypatch, "control", "wt-root")
        child = _seed(
            tmp_path, monkeypatch, "product", "wt-child",
            owner_ref="anomalous-potato/control/wt-root",
        )

        class AmbiguousConfig:
            @property
            def default_repo(self) -> Any:
                raise KeyError("no default repo")

        monkeypatch.setattr(
            "agent_worktrees.config.load_project_config", lambda *args: AmbiguousConfig(),
        )
        assert resolve_origin_identity(
            child, project="product", this_machine="anomalous-potato",
        ) is None

    def test_private_origin_snapshot_and_opt_out(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_worktrees.origin_identity import resolve_origin_identity

        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = "codename"
        _seed(tmp_path, monkeypatch, "control", "wt-root", config=root_config)
        child = _seed(
            tmp_path, monkeypatch, "product", "wt-child",
            owner_ref="anomalous-potato/control/wt-root",
        )
        kwargs = {"project": "product", "this_machine": "anomalous-potato"}
        assert resolve_origin_identity(child, **kwargs) == {
            "worktree_id": "wt-root", "machine": "anomalous-potato", "project": "control",
        }
        root_config.default_repo.pr.source_attribution = False
        assert resolve_origin_identity(child, **kwargs) is None

    @pytest.mark.parametrize("owner", [
        None, "remote/control/wt-root", "anomalous-potato/control/missing",
        "anomalous-potato/../wt-root", "anomalous-potato/product/wt-child",
    ])
    def test_unresolved_origin_is_omitted(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str | None) -> None:
        from agent_worktrees.origin_identity import resolve_origin_identity

        child = _seed(tmp_path, monkeypatch, "product", "wt-child", owner_ref=owner)
        assert resolve_origin_identity(
            child, project="product", this_machine="anomalous-potato",
        ) is None

    def test_leaf_handoff_during_capture_is_not_published(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_worktrees.origin_identity import resolve_origin_identity

        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = "codename"
        _seed(tmp_path, monkeypatch, "control", "wt-root", config=root_config)
        child = _seed(
            tmp_path, monkeypatch, "product", "wt-child",
            owner_ref="anomalous-potato/control/wt-root",
        )
        original = root_chain._walk_to_root
        calls = 0

        def walk(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            result = original(*args, **kwargs)
            calls += 1
            if calls == 1:
                path = tmp_path / ".product" / "worktrees" / "wt-child.yaml"
                current = tracking.load_record(path)
                current.owner_ref = None
                tracking.save_record(current, path)
            return result

        monkeypatch.setattr(root_chain, "_walk_to_root", walk)
        assert resolve_origin_identity(
            child, project="product", this_machine="anomalous-potato",
        ) is None

    def test_origin_reaches_only_cipher_boundary(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        from agent_worktrees import identity_marker

        root_config = _cfg()
        root_config.default_repo.pr.source_attribution = "codename"
        _seed(tmp_path, monkeypatch, "control", "private-root", config=root_config)
        child = _seed(
            tmp_path, monkeypatch, "product", "wt-child",
            owner_ref="anomalous-potato/control/private-root",
        )
        captured: dict[str, Any] = {}

        def encrypt(payload: dict[str, Any]) -> str:
            captured.update(payload)
            return "opaque-token"

        monkeypatch.setattr(identity_marker, "encrypt_identity_payload", encrypt)
        marker = root_chain.build_codename_marker_with_root(
            "harbor-lattice", child,
            types.SimpleNamespace(repo_name="product", machine="anomalous-potato"),
        )
        assert captured["origin"]["worktree_id"] == "private-root"
        assert attribution_parse_marker(marker)["enc"] == "opaque-token"
        assert "private-root" not in marker
        assert "anomalous-potato" not in marker


class TestMarkerComposition:
    @pytest.mark.parametrize("surface", ["initial", "prepare", "refresh"])
    def test_public_short_ids_use_the_same_root_snapshot(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, surface: str,
    ) -> None:
        from agent_worktrees import attribution_prepare_cli, pr_ops
        from agent_worktrees.providers import attribution

        root = _seed(tmp_path, monkeypatch, "harness", "root-c3d4",
                     codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "private-host-win-20261201-123456-a1b2",
            owner_ref="anomalous-potato/harness/root-c3d4#s1",
            codename="harbor-lattice", codename_source="built-in",
        )
        config = _PROJECT_CONFIGS["ext"]
        config.repo_name = "ext"
        config.default_repo.pr.source_attribution = "codename"
        config.repos = {"ext": config.default_repo}
        # A legacy bare-name freeze must retain its decision on a later publication.
        assert root_chain.resolve_root_codename(child, project="ext") == "amber-thicket"
        root.codename = "changed-vocabulary"
        tracking.save_record(root, tmp_path / ".harness" / "worktrees" / "root-c3d4.yaml")
        if surface == "initial":
            body = root_chain.compose_codename_body("Authored", child.codename, True, child, config)
        elif surface == "prepare":
            body = attribution_prepare_cli.prepare("Authored", child, config, head="abc")["body"]
        else:
            captured: list[str] = []
            pr = tracking.PRRecord(
                state="open", branch="feature/fixture", provider="gitea",
                repo="example/project", number=42, attribution_mode="codename",
                attribution_explicit=False,
            )
            config.default_repo.pr.provider = "gitea"
            config.default_repo.pr.api_base = ""
            config.default_repo.pr.token_env = ""
            def publish(repo: str, number: int, marker: str, **kwargs: object) -> str:
                captured.append(marker)
                return ""

            monkeypatch.setattr("agent_worktrees.providers.account_token_for_slug", lambda *a: None)
            monkeypatch.setattr(
                "agent_worktrees.providers.get_provider",
                lambda *a: types.SimpleNamespace(
                    publish_source_marker=publish,
                ),
            )
            assert pr_ops.refresh_source_attribution(
                child.worktree_id, cast(cfg.Config, config), child, pr, "abc",
            ) == ""
            body = captured[0]
        fields = attribution.parse_marker(body)
        assert fields == {"codename": "harbor-lattice-a1b2", "root": "amber-thicket-c3d4"}
        assert child.worktree_id not in body and "private-host" not in body
        assert child.codename == "harbor-lattice"

    @pytest.mark.parametrize("verifiable", [True, False])
    def test_changed_chain_revalidates_both_root_name_and_suffix(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verifiable: bool,
    ) -> None:
        first = _seed(tmp_path, monkeypatch, "harness", "root-a1b2",
                      codename="amber-thicket", codename_source="built-in")
        _seed(tmp_path, monkeypatch, "harness", "other-c3d4",
              codename="quiet-widget", codename_source="built-in")
        child = _seed(tmp_path, monkeypatch, "ext", "child-beef",
                      owner_ref="anomalous-potato/harness/root-a1b2#s1")
        compute = root_chain._ensure_publishable_root_codename
        hop_identity = root_chain._hop_identity
        calls: list[str] = []

        def identity(
            project: str | None, record: tracking.WorktreeRecord,
        ) -> tuple[str | None, str, str, str] | None:
            if not verifiable and record.worktree_id == "other-c3d4":
                return None
            return hop_identity(project, record)

        def reassign(
            root: tracking.WorktreeRecord, project: str | None, *, ensure: bool,
        ) -> str | None:
            value = compute(root, project, ensure=ensure)
            calls.append(root.worktree_id)
            if root.worktree_id == first.worktree_id:
                first.owner_ref = "anomalous-potato/harness/other-c3d4#s2"
                tracking.save_record(first, tmp_path / ".harness" / "worktrees" / "root-a1b2.yaml")
            return value

        monkeypatch.setattr(root_chain, "_ensure_publishable_root_codename", reassign)
        monkeypatch.setattr(root_chain, "_hop_identity", identity)
        assert root_chain.resolve_root_codename(
            child, project="ext", include_short_id=True,
        ) == ("quiet-widget-c3d4" if verifiable else None)
        assert calls == (["root-a1b2", "other-c3d4"] if verifiable else ["root-a1b2"])

    def test_build_codename_marker_with_root_includes_root_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        config = types.SimpleNamespace(repo_name="ext")
        marker = root_chain.build_codename_marker_with_root(
            "harbor-lattice", child, config,
        )
        assert marker == (
            "<!-- agent-worktrees:source codename=harbor-lattice "
            "root=amber-thicket -->"
        )

    def test_build_codename_marker_with_root_omits_field_when_unresolved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        child = _seed(tmp_path, monkeypatch, "ext", "wt-child")
        config = types.SimpleNamespace(repo_name="ext")
        marker = root_chain.build_codename_marker_with_root(
            "harbor-lattice", child, config,
        )
        assert marker == "<!-- agent-worktrees:source codename=harbor-lattice -->"

    def test_compose_codename_body_strips_stale_marker_when_not_published(self) -> None:
        body = "hello\n\n<!-- agent-worktrees:source codename=stale -->\n"
        result = root_chain.compose_codename_body(
            body, "harbor-lattice", False, None, None,
        )
        assert "agent-worktrees:source" not in result
        assert "hello" in result

    def test_compose_codename_body_appends_marker_when_published(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _seed(tmp_path, monkeypatch, "harness", "wt-root",
              codename="amber-thicket", codename_source="built-in")
        child = _seed(
            tmp_path, monkeypatch, "ext", "wt-child",
            owner_ref="anomalous-potato/harness/wt-root#s1",
        )
        config = types.SimpleNamespace(repo_name="ext")
        result = root_chain.compose_codename_body(
            "hello", "harbor-lattice", True, child, config,
        )
        assert "codename=harbor-lattice" in result
        assert "root=amber-thicket" in result


class TestIdentityMarkerIntegration:
    """``enc=<identity>`` is a THIRD, independent layer (effort
    ``pr-attribution-codenames``, encrypted-identity-marker slice) -- these
    tests use a real (ephemeral, test-only) key via
    ``identity_marker.load_identity_key`` so the full encrypt round-trip
    through ``build_codename_marker_with_root``/``compose_codename_body``
    is exercised, not just the marker-shape plumbing.
    """

    @pytest.fixture
    def _with_identity_key(self, monkeypatch: pytest.MonkeyPatch) -> bytes:
        from agent_worktrees import identity_marker

        key = b"\x11" * identity_marker.KEY_BYTES
        monkeypatch.setattr(
            "agent_worktrees.identity_marker.load_identity_key", lambda: key,
        )
        return key

    def test_build_codename_marker_with_root_includes_identity_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _with_identity_key: bytes,
    ) -> None:
        from agent_worktrees import identity_marker

        child = _seed(tmp_path, monkeypatch, "ext", "wt-child", machine="my-machine")
        config = types.SimpleNamespace(repo_name="ext")
        marker = root_chain.build_codename_marker_with_root(
            "harbor-lattice", child, config, "deadbeef",
        )
        assert "codename=harbor-lattice" in marker
        parsed = attribution_parse_marker(marker)
        assert "enc" in parsed
        payload = identity_marker.decrypt_identity_payload(
            parsed["enc"], key=_with_identity_key,
        )
        assert payload["worktree_id"] == "wt-child"
        assert payload["machine"] == "my-machine"
        assert payload["head"] == "deadbeef"
        assert payload["project"] == "ext"

    def test_compose_codename_body_includes_identity_field(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _with_identity_key: bytes,
    ) -> None:
        child = _seed(tmp_path, monkeypatch, "ext", "wt-child")
        config = types.SimpleNamespace(repo_name="ext")
        result = root_chain.compose_codename_body(
            "hello", "harbor-lattice", True, child, config,
        )
        assert "enc=" in result

    def test_short_handles_preserve_both_private_identities(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _with_identity_key: bytes,
    ) -> None:
        from agent_worktrees import identity_marker

        root = _seed(tmp_path, monkeypatch, "harness", "root-c3d4",
                     codename="amber-thicket", codename_source="built-in")
        _PROJECT_CONFIGS["harness"].default_repo.pr.source_attribution = "codename"
        child = _seed(
            tmp_path, monkeypatch, "ext", "child-a1b2",
            owner_ref="anomalous-potato/harness/root-c3d4#s1",
            codename="harbor-lattice", codename_source="built-in",
        )
        config = types.SimpleNamespace(repo_name="ext", machine="anomalous-potato")
        assert child.codename is not None
        marker = root_chain.build_codename_marker_with_root(child.codename, child, config)
        fields = attribution_parse_marker(marker)
        assert fields["codename"] == "harbor-lattice-a1b2"
        assert fields["root"] == "amber-thicket-c3d4"
        payload = identity_marker.decrypt_identity_payload(fields["enc"], key=_with_identity_key)
        assert payload["worktree_id"] == child.worktree_id
        assert payload["machine"] == "anomalous-potato"
        assert payload["origin"] == {
            "worktree_id": root.worktree_id, "project": "harness", "machine": "anomalous-potato",
        }
        assert "anomalous-potato" not in marker and root.worktree_id not in marker

    def test_no_identity_field_without_a_key(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        child = _seed(tmp_path, monkeypatch, "ext", "wt-child")
        config = types.SimpleNamespace(repo_name="ext")
        marker = root_chain.build_codename_marker_with_root(
            "harbor-lattice", child, config,
        )
        assert "enc=" not in marker

    def test_no_identity_field_for_untracked_worktree(self, _with_identity_key: bytes) -> None:
        result = root_chain.compose_codename_body(
            "hello", "harbor-lattice", True, None, None,
        )
        assert "enc=" not in result


def attribution_parse_marker(marker: str) -> dict[str, str]:
    from agent_worktrees.providers import attribution

    parsed = attribution.parse_marker(marker)
    assert parsed is not None
    return parsed
