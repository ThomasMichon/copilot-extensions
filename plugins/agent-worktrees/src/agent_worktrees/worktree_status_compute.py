"""Per-worktree status bundle fact-assembly (agent-worktrees-external-status-
accelerator effort, Phase 2).

Git disposition shares :mod:`worktree_git_facts` with the classify/list path,
including tracking closure and session-turn refinement. Bundles request a
fetch, keep liveness separate from git, and use the record's cached turn count.
:mod:`worktree_status_daemon` wraps :func:`compute` with the cache layer;
:mod:`session_tracking_cli` calls it as the uncoalesced fallback. Both request
servers run inside the same resident status-monitor, with distinct wire shapes.
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable, Sequence
from typing import Any, Protocol

from . import config as cfg
from . import disposition_history, downstream_obligations, sessions, tracking, worktree_git_facts, push_timeout, git_ops


class _CleanupOwner(Protocol):
    def run_observation(
        self, project: str, anchor: str | None, path: str | None,
        compute: Callable[[], git_ops.WorktreeStateInfo],
    ) -> git_ops.WorktreeStateInfo: ...


def _worktree_status_fact(
    value: object,
    *,
    confirmed: bool,
    observed_at: float,
    unavailable: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Wrap one fact per the effort's response shape: never a single
    all-or-nothing freshness flag for the whole bundle (see the
    ``agent-worktrees-external-status-accelerator`` effort README's Phase 1
    design and the vision's ``marked-not-multiplied-uncertainty``)."""
    fact: dict[str, Any] = {"value": value, "confirmed": confirmed, "observed_at": observed_at}
    if unavailable:
        fact["unavailable"] = list(unavailable)
    return fact


def refresh_unconfirmed_liveness(
    project: str, worktree_id: str, bundle: dict[str, Any],
) -> dict[str, Any]:
    """Keep an explicit native refresh independent of resident Git custody."""
    if (
        bundle.get("project") != project or bundle.get("worktree_id") != worktree_id
        or not isinstance(bundle.get("facts"), dict)
        or not isinstance(bundle["facts"].get("liveness"), dict)
        or bundle["facts"]["liveness"].get("confirmed") is True
    ):
        return bundle
    record = tracking.load_record_by_id(
        worktree_id, tracking_path=cfg.project_dir(project) / "worktrees",
    )
    if record is None or record.worktree_id != worktree_id:
        raise ValueError("Worktree identity changed during status refresh")
    verdict = sessions.verify_worktree_active(record)
    if not verdict.probes_ok:
        return bundle
    return {
        **bundle,
        "facts": {
            **bundle["facts"],
            "liveness": _worktree_status_fact(
                dataclasses.asdict(verdict), confirmed=True, observed_at=time.time(),
            ),
        },
    }


def compute(
    project: str, worktree_id: str, *, cleanup_owner: _CleanupOwner | None = None,
) -> dict[str, Any]:
    """Assemble the full per-worktree status bundle
    (agent-worktrees-external-status-accelerator effort, Phase 2).

    This is the raw fact-assembly function `worktree_status_daemon
    .build_cached_compute` wraps with the cache layer -- it always computes
    live (no caching of its own); staleness/force semantics live entirely in
    :mod:`worktree_status_cache`. Resolves the record itself from
    ``project``/``worktree_id`` -- never trusts a caller-serialized record,
    mirroring ``_classify_daemon_compute``'s own contract.

    Every fact is independently wrapped via :func:`_worktree_status_fact`: a
    fact this pass could not confirm (an exception, a timeout) renders
    ``confirmed: false`` with the best available last-known value (``None``
    when there is none) rather than raising past this call or fabricating a
    value -- a bundle-wide failure here would otherwise surface as a bare
    exception through the coalescing server to every joined caller, which is
    reserved for a genuinely unresolvable identity (no such project/worktree),
    not a single fact's transient failure.

    Raises only when ``project``/``worktree_id`` do not resolve to a real
    tracked record at all -- there is no bundle to return in that case.
    """
    started_at = time.time()
    tracking_path = cfg.project_dir(project) / "worktrees"
    record = tracking.load_record_by_id(worktree_id, tracking_path=tracking_path)
    if record is None:
        raise ValueError(f"no tracked worktree {worktree_id!r} in project {project!r}")
    if record.worktree_id != worktree_id:
        # `load_record_by_id` resolves the file by its *filename* (already
        # path-traversal-validated by the caller), but never checks that the
        # YAML's own `worktree_id` field actually matches -- a tampered or
        # concurrently-replaced record could declare a different identity
        # entirely. Without this check the bundle would be labeled
        # `worktree_id` yet assembled from (and cached under) a different
        # worktree's facts.
        raise ValueError(
            f"tracked record for {worktree_id!r} declares a different "
            f"identity {record.worktree_id!r} -- refusing to serve it"
        )

    facts: dict[str, dict[str, Any]] = {}

    try:
        # `include_control_plane_related_pr=False`: this call only reads
        # `config.default_repo.remote`/`default_branch` for the fetch/classify
        # call below, never any repo's `pr:` overlay -- the ONLY thing
        # `_control_plane_related_pr_map()` (the default-True path) computes.
        # That control-plane related-index resolution is real per-request cost
        # (observed ~5s on a machine with a nontrivial repo topology), which a
        # per-worktree status read (meant to be fast/coalesced/cached, see the
        # module docstring) cannot afford to pay for data it never uses --
        # confirmed live: every one of this session's `worktree-status-audit`
        # runs found `cache_freshness_bounds` violations and
        # `daemon.responsive: false` traced to this single unnecessary ~5s
        # tax stacking with the real ~3-5s `fetch=True` git call, together
        # blowing well past `REQUEST_DEADLINE_S`/the audit's freshness bound.
        config = cfg.load_config(
            path=cfg.project_dir(project) / "config.yaml",
            project=project,
            include_control_plane_related_pr=False,
        )
        repo = config.default_repo

        def observe() -> git_ops.WorktreeStateInfo:
            return worktree_git_facts.compute(
                record, repo=repo, fetch=True, active_paths=None,
                session_turns=record.session_turns or 0,
            )
        info = (
            cleanup_owner.run_observation(project, repo.anchor, record.worktree_path, observe)
            if cleanup_owner is not None else observe()
        )
        git_confirmed = not (info.fetch_requested and info.fetch_failed) and (
            not git_ops._windows_observation() or info.state != git_ops.WorktreeState.UNKNOWN
        )
        facts["git_state"] = _worktree_status_fact(
            dataclasses.asdict(info), confirmed=git_confirmed, observed_at=time.time()
        )
    except (push_timeout.ObservationCleanupError, push_timeout.ObservationCleanupPending):
        raise
    except Exception:
        # A transient classification failure must not present as "no
        # information" when the durable record already carries a last-known
        # state (`WorktreeRecord.git_state`, a plain state string) -- retain
        # that rather than fabricating detail we don't have, per the
        # "confirmed: false" contract's own "best available last-known
        # value" requirement.
        last_known = {"state": record.git_state} if record.git_state else None
        facts["git_state"] = _worktree_status_fact(
            last_known, confirmed=False, observed_at=time.time()
        )

    try:
        git_value = facts["git_state"]["value"]
        downstream = downstream_obligations.project(record, git_value.get("state") if git_value else None)
        if downstream is not None:
            facts["downstream_obligations"] = _worktree_status_fact(
                downstream, confirmed=downstream["confirmed"], observed_at=time.time(),
            )
    except Exception:
        facts["downstream_obligations"] = _worktree_status_fact(
            None, confirmed=False, observed_at=time.time(),
        )

    try:
        from . import lineage_surfaces

        facts["lineage"] = _worktree_status_fact(
            lineage_surfaces.worktree_lineage(record), confirmed=True, observed_at=time.time()
        )
    except Exception:
        facts["lineage"] = _worktree_status_fact(None, confirmed=False, observed_at=time.time())

    try:
        # Cheap and always confirmable: both values are durable record state
        # (``WorktreeRecord.sessions``/``.session_turns``, already cached by
        # every refresh -- see ``tracking.py``'s own `session_turns` field
        # docstring) rather than a fresh probe, so this never needs the
        # "best available last-known value" degraded path the git/liveness
        # facts above use. Mirrors the LOCAL Picker's own `session_count`/
        # `turn_count` computation (`__main__.py`'s `len(rec.sessions)`) so a
        # remote relay consumer (e.g. agent-dispatch's Tasks board) renders
        # the exact same numbers a local Worktrees row would.
        facts["session_length"] = _worktree_status_fact(
            {
                "session_count": len(record.sessions or ()),
                "turn_count": record.session_turns,
            },
            confirmed=True,
            observed_at=time.time(),
        )
    except Exception:
        facts["session_length"] = _worktree_status_fact(
            None, confirmed=False, observed_at=time.time()
        )

    def _liveness_last_known() -> dict[str, bool | None] | None:
        # `WorktreeRecord` persists cached `mux_live`/`bound_live` hints
        # (see `tracking.stamp_mux_live`/`stamp_bound_live`) even though the
        # authoritative `verify_worktree_active` probe failed/degraded this
        # pass.
        if record.mux_live is not None or record.bound_live is not None:
            return {"mux_live": record.mux_live, "bound_live": record.bound_live}
        return None

    try:
        verdict = sessions.verify_worktree_active(record)
        if verdict.probes_ok:
            facts["liveness"] = _worktree_status_fact(
                dataclasses.asdict(verdict), confirmed=True, observed_at=time.time()
            )
        else:
            # `verify_worktree_active` is itself fail-open: a degraded mux/
            # reclaim probe returns `LiveVerdict(probes_ok=False)` rather
            # than raising, so this branch -- not the `except` below -- is
            # what actually reaches the transient-failure case. Retain the
            # record's own last-known hints per the same contract as
            # git_state above, rather than serializing the partial/default
            # verdict as if it were a real observation.
            facts["liveness"] = _worktree_status_fact(
                _liveness_last_known(),
                confirmed=False,
                observed_at=time.time(),
                unavailable=verdict.unavailable_observations or None,
            )
    except Exception as exc:
        facts["liveness"] = _worktree_status_fact(
            _liveness_last_known(),
            confirmed=False,
            observed_at=time.time(),
            unavailable=[str(exc) or type(exc).__name__],
        )

    try:
        # `resources` is the OUTWARD claim ledger (what this worktree holds);
        # `owner_ref` is the INWARD link (whose claim this worktree itself
        # answers to, e.g. a knowledge worktree paired to a harness worktree).
        # A consumer needs both to render the complete claims graph.
        claims = {
            "resources": [claim.to_dict() for claim in record.resources],
            "owner_ref": record.owner_ref,
        }
        facts["claims"] = _worktree_status_fact(claims, confirmed=True, observed_at=time.time())
    except Exception:
        facts["claims"] = _worktree_status_fact(None, confirmed=False, observed_at=time.time())

    try:
        history = disposition_history.read(worktree_id, limit=20, tracking_path=tracking_path)
        disposition = {
            "title": record.title,
            "summary": record.summary,
            "follow_up": record.follow_up,
            "paused": record.paused,
            "resume_count": record.resume_count,
            "status": str(record.status),
            "history": history,
        }
        facts["disposition"] = _worktree_status_fact(
            disposition, confirmed=True, observed_at=time.time()
        )
    except Exception:
        facts["disposition"] = _worktree_status_fact(None, confirmed=False, observed_at=time.time())

    return {
        "worktree_id": worktree_id,
        "project": project,
        "machine": record.machine,
        **(record.machine_fields if record.machine_identity is not None else {}),
        "started_at": started_at,
        "as_of": time.time(),
        "facts": facts,
    }
