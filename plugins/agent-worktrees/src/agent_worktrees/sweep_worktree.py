"""Durable local safety evidence for finalized-then-pruned child worktrees.

When a child worktree's tracking ``.yaml`` record has been pruned
(``load_claim_child_record`` returns ``(None, True)``), ``sweep.safe_of()``
consults durable local evidence before sparing:
1. Durable ``claim_history`` entries recording a ``finalized`` or non-abandoned
   ``released`` transition for the child worktree ref (failing closed when the
   latest event is ``claimed``/``reassigned``/``abandoned``/``orphaned`` or
   carries a failure note).
2. Local upstream branch containment when ``refs/heads/worktree/<id>`` still
   exists in the child project's anchor repository.

Anything that cannot be positively proven returns ``None`` (fail closed).
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from . import (
    claim_history,
    config as cfg,
    git_acquisition_budget,
    git_ops,
    git_repository_environment,
    tracking_claims,
)

_UNSAFE_HISTORY_NOTE_TOKENS = ("abandon", "orphan", "fail", "cancel", "error")
_DEFAULT_HISTORY_FOR_REF = claim_history.history_for_ref
_CENSUS_BUDGET_SECONDS = 5.0


def _candidate_worktree_refs(
    ref: str, config: cfg.Config | None = None,
) -> tuple[str, ...]:
    raw = (ref or "").strip()
    if not raw:
        return ()
    candidates: list[str] = [raw]
    bare = tracking_claims.decanonicalize_ref(
        raw, expected_kinds=frozenset({"worktree"}),
    )
    if bare and bare not in candidates:
        candidates.append(bare)
    parsed = tracking_claims.parse_claim_ref(bare)
    if parsed is not None:
        machine = parsed.machine or (getattr(config, "machine", "") if config is not None else "")
        project = parsed.project or (getattr(config, "repo_name", "") if config is not None else "")
        if machine and project and parsed.worktree_id:
            qualified = tracking_claims.format_claim_ref(
                machine, project, parsed.worktree_id,
            )
            if qualified not in candidates:
                candidates.append(qualified)
    return tuple(candidates)


def _resolve_git_common_dir(anchor: str) -> Path | None:
    anchor_path = Path(anchor)
    dot_git = anchor_path / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            raw = text[7:].strip()
            git_dir = Path(raw)
            if not git_dir.is_absolute():
                git_dir = (anchor_path / git_dir).resolve()
            commondir = git_dir / "commondir"
            if commondir.is_file():
                try:
                    rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
                    if rel:
                        common = Path(rel)
                        return common if common.is_absolute() else (git_dir / common).resolve()
                except OSError:
                    return None
            return git_dir
    if (anchor_path / "HEAD").is_file() and (anchor_path / "objects").is_dir():
        return anchor_path
    return None


def anchor_worktrees_sig(anchor: str) -> tuple[Any, ...] | None:
    """Stat-only signature of the anchor's HEAD, ``worktrees`` dir, and nested worktree HEADs.

    Captures linked worktree additions/removals AND branch switches on existing
    linked checkouts (which mutate ``worktrees/<name>/HEAD`` without changing
    the parent ``worktrees`` directory mtime) with zero Git subprocesses.
    """
    git_dir = _resolve_git_common_dir(anchor)
    if git_dir is None:
        return None
    parts: list[Any] = []
    head_file = git_dir / "HEAD"
    try:
        hst = head_file.stat()
        parts.append(("HEAD", hst.st_dev, hst.st_ino, hst.st_size, hst.st_mtime_ns))
    except OSError:
        parts.append(("HEAD", None))
    wt_dir = git_dir / "worktrees"
    try:
        wst = wt_dir.stat()
        parts.append(("worktrees", wst.st_dev, wst.st_ino, wst.st_mtime_ns))
    except OSError:
        return tuple(parts)
    nested: list[tuple[Any, ...]] = []
    try:
        with os.scandir(wt_dir) as it:
            for entry in it:
                if not entry.is_dir(follow_symlinks=False):
                    continue
                nhead = Path(entry.path) / "HEAD"
                try:
                    nst = nhead.stat()
                    nested.append((
                        entry.name, nst.st_dev, nst.st_ino, nst.st_size, nst.st_mtime_ns,
                    ))
                except OSError:
                    nested.append((entry.name, None))
    except OSError:
        return None
    nested.sort()
    parts.extend(nested)
    return tuple(parts)


def collect_anchor_head_snapshots(
    anchor: str,
) -> tuple[
    tuple[int, int, int] | None,
    tuple[tuple[Path, tuple[int, int, int, int] | None], ...],
] | None:
    """Collect ``(worktrees_dir_sig, ((head_path, stat_sig), ...))`` OUTSIDE record locks."""
    git_dir = _resolve_git_common_dir(anchor)
    if git_dir is None:
        return None
    head_paths: list[Path] = [git_dir / "HEAD"]
    wt_dir = git_dir / "worktrees"
    wt_dir_sig: tuple[int, int, int] | None = None
    try:
        wst = wt_dir.stat()
        wt_dir_sig = (wst.st_dev, wst.st_ino, wst.st_mtime_ns)
    except OSError:
        wt_dir_sig = None
    if wt_dir_sig is not None:
        try:
            with os.scandir(wt_dir) as it:
                names = sorted(
                    entry.name for entry in it if entry.is_dir(follow_symlinks=False)
                )
            for name in names:
                head_paths.append(wt_dir / name / "HEAD")
        except OSError:
            return None
    snaps: list[tuple[Path, tuple[int, int, int, int] | None]] = []
    for hp in head_paths:
        try:
            st = hp.stat()
            snaps.append((hp, (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)))
        except OSError:
            snaps.append((hp, None))
    return (wt_dir_sig, tuple(snaps))


def anchor_head_snapshots_unchanged(
    anchor: str,
    before: tuple[
        tuple[int, int, int] | None,
        tuple[tuple[Path, tuple[int, int, int, int] | None], ...],
    ] | None,
) -> bool:
    """Verify pre-collected HEAD snapshots under lock with ZERO Git or directory walks."""
    if before is None:
        return anchor_worktrees_dir_sig(anchor) is None
    wt_dir_sig_before, head_snaps = before
    if anchor_worktrees_dir_sig(anchor) != wt_dir_sig_before:
        return False
    for hp, sig_before in head_snaps:
        try:
            st = hp.stat()
            cur: tuple[int, int, int, int] | None = (
                st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns,
            )
        except OSError:
            cur = None
        if cur != sig_before:
            return False
    return True


def child_branch_ref_sig(
    anchor: str, worktree_id: str,
) -> tuple[tuple[int, int, int, int] | None, tuple[int, int, int, int] | None] | None:
    """O(1) stat signature of the child's loose branch ref and ``packed-refs``."""
    git_dir = _resolve_git_common_dir(anchor)
    if git_dir is None:
        return None
    loose = git_dir / "refs" / "heads" / "worktree" / worktree_id
    packed = git_dir / "packed-refs"

    def _stat_sig(p: Path) -> tuple[int, int, int, int] | None:
        try:
            st = p.stat()
            return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        except OSError:
            return None

    return (_stat_sig(loose), _stat_sig(packed))


def anchor_worktrees_dir_sig(anchor: str) -> tuple[int, int, int] | None:
    """O(1) single-stat signature of the anchor's ``worktrees`` directory (no scandir)."""
    git_dir = _resolve_git_common_dir(anchor)
    if git_dir is None:
        return None
    try:
        st = (git_dir / "worktrees").stat()
        return (st.st_dev, st.st_ino, st.st_mtime_ns)
    except OSError:
        return None


class WorktreeHistoryIndex:
    """Incrementally refreshed per-sweep index of ``kind='worktree'`` ledger entries.

    Orders events strictly by monotonic ledger append order (immune to wall-clock
    adjustments) and detects file growth/replacement via ``stat()`` so mid-sweep
    reactivations immediately invalidate previously cached finalization proofs
    without rescanning an unchanged ledger.
    """

    def __init__(self) -> None:
        self._file_id: tuple[int, int] | None = None
        self._last_stat: tuple[int, int, int, int] | None = None
        self._offset: int = 0
        self._order: int = 0
        self._latest_by_ref: dict[str, tuple[int, dict[str, Any]]] = {}
        self._unreadable: bool = False
        # anchor_str -> (worktrees_and_heads_stat_sig, (branches, paths) | None)
        self._anchor_census: dict[
            str, tuple[tuple[Any, ...] | None, tuple[set[str], set[str]] | None],
        ] = {}

    def anchor_census(self, anchor: str) -> tuple[set[str], set[str]] | None:
        """Bounded, per-sweep cached ``git worktree list --porcelain`` ``(branches, paths)``.

        Returns ``None`` on error/timeout (caller fails closed). Revalidates
        against ``HEAD`` + ``.git/worktrees/*/HEAD`` stat signatures so both new
        checkouts and branch switches invalidate immediately, and isolates the
        Git subprocess from inherited ``GIT_DIR`` / ``GIT_WORK_TREE``.
        """
        sig = anchor_worktrees_sig(anchor)
        cached = self._anchor_census.get(anchor)
        if cached is not None and cached[0] == sig:
            return cached[1]
        try:
            with (
                git_repository_environment.repository_identity_scope(),
                git_acquisition_budget.acquisition_budget(
                    time.monotonic() + _CENSUS_BUDGET_SECONDS,
                ),
            ):
                listed = git_ops.git(
                    "worktree", "list", "--porcelain",
                    cwd=anchor, check=False, timeout=_CENSUS_BUDGET_SECONDS,
                )
        except Exception:
            self._anchor_census[anchor] = (sig, None)
            return None
        if listed.returncode != 0:
            self._anchor_census[anchor] = (sig, None)
            return None
        branches: set[str] = set()
        paths: set[str] = set()
        for line in listed.stdout.splitlines():
            stripped = line.strip()
            if stripped.startswith("branch "):
                branches.add(stripped[7:].strip())
            elif stripped.startswith("worktree "):
                raw_wt = stripped[9:].strip()
                if raw_wt:
                    try:
                        paths.add(str(Path(raw_wt).resolve()))
                    except OSError:
                        paths.add(raw_wt)
        result = (branches, paths)
        self._anchor_census[anchor] = (sig, result)
        return result

    def _reset(self, *, unreadable: bool = False) -> None:
        self._file_id = None
        self._last_stat = None
        self._offset = 0
        self._order = 0
        self._latest_by_ref.clear()
        self._unreadable = unreadable

    @property
    def unreadable(self) -> bool:
        return self._unreadable

    def _refresh(self) -> None:
        path = claim_history.history_path()
        try:
            st = path.stat()
        except FileNotFoundError:
            self._reset(unreadable=False)
            return
        except OSError:
            self._reset(unreadable=True)
            return

        file_id = (st.st_dev, st.st_ino)
        stat_sig = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
        if stat_sig == self._last_stat:
            return

        if file_id != self._file_id or st.st_size < self._offset or self._unreadable:
            self._reset(unreadable=False)
            self._file_id = file_id

        try:
            with open(path, "rb") as handle:
                handle.seek(self._offset)
                chunk = handle.read()
        except OSError:
            self._reset(unreadable=True)
            return

        if not chunk:
            self._last_stat = stat_sig
            self._unreadable = False
            return

        last_nl = chunk.rfind(b"\n")
        if last_nl < 0:
            # Incomplete trailing line: keep cursor before it and suppress cached proofs.
            self._last_stat = None
            self._unreadable = True
            return

        complete = chunk[:last_nl + 1]
        has_partial_tail = last_nl < len(chunk) - 1
        parsed_entries: list[tuple[str, dict[str, Any]]] = []
        for raw_bytes in complete.splitlines():
            raw = raw_bytes.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            try:
                entry = json.loads(raw)
            except Exception:
                # A malformed line (e.g. an interrupted invalidation append
                # concatenated with a retry) makes history safety unproven;
                # cache unreadable for this stat signature and replay from 0
                # if the file later changes.
                self._reset(unreadable=True)
                self._file_id = file_id
                self._last_stat = stat_sig
                return
            if not isinstance(entry, dict):
                self._reset(unreadable=True)
                self._file_id = file_id
                self._last_stat = stat_sig
                return
            if entry.get("kind") != "worktree":
                continue
            entry_ref = entry.get("ref")
            if not isinstance(entry_ref, str) or not entry_ref:
                continue
            parsed_entries.append((entry_ref, entry))

        self._offset += len(complete)
        for entry_ref, entry in parsed_entries:
            self._latest_by_ref[entry_ref] = (self._order, entry)
            self._order += 1

        if has_partial_tail:
            # Trailing fragment still being written: hold cursor before it and fail closed.
            self._last_stat = None
            self._unreadable = True
        else:
            self._last_stat = stat_sig
            self._unreadable = False

    def latest_for_candidates(
        self, candidates: tuple[str, ...],
    ) -> dict[str, Any] | None:
        if claim_history.history_for_ref is _DEFAULT_HISTORY_FOR_REF:
            self._refresh()
            if self._unreadable:
                return None
            best: tuple[int, dict[str, Any]] | None = None
            for candidate in candidates:
                found = self._latest_by_ref.get(candidate)
                if found is not None and (best is None or found[0] > best[0]):
                    best = found
            return best[1] if best is not None else None

        # Fallback when a test monkeypatches claim_history.history_for_ref directly.
        self._unreadable = False
        events: list[tuple[int, dict[str, Any]]] = []
        seen_order = 0
        for candidate in candidates:
            for entry in claim_history.history_for_ref(candidate):
                if not isinstance(entry, dict) or entry.get("kind") != "worktree":
                    continue
                events.append((seen_order, entry))
                seen_order += 1
        if not events:
            return None
        return events[-1][1]


def _history_entry_for_pruned_child(
    ref: str,
    config: cfg.Config | None = None,
    *,
    history_index: WorktreeHistoryIndex | None = None,
) -> tuple[bool | None, dict[str, Any] | None]:
    """Tri-state durable-history verdict plus the winning entry for a pruned child.

    - ``(True, entry)``: latest ``kind='worktree'`` event positively proves finalization.
    - ``(False, entry_or_None)``: explicit non-finalized lifecycle history exists
      OR the history ledger is currently unreadable/incomplete; caller must fail
      closed without falling back to branch containment.
    - ``(None, None)``: no ``kind='worktree'`` lifecycle history exists for ``ref``
      (caller may consult local upstream branch containment).
    """
    candidates = _candidate_worktree_refs(ref, config)
    if not candidates:
        return (None, None)
    index = history_index if history_index is not None else WorktreeHistoryIndex()
    latest = index.latest_for_candidates(candidates)
    if index.unreadable:
        return (False, None)
    if latest is None:
        return (None, None)
    event = str(latest.get("event") or "").strip().lower()
    note = str(latest.get("note") or "").strip().lower()
    if any(token in note for token in _UNSAFE_HISTORY_NOTE_TOKENS):
        return (False, latest)
    if event == "finalized":
        return (True, latest)
    if event == "released" and "finalized" in note:
        return (True, latest)
    return (False, latest)


def _checkout_survives_for_pruned_child(
    worktree_id: str,
    branch: str,
    repo: cfg.RepoConfig,
    *,
    history_index: WorktreeHistoryIndex | None = None,
    recorded_worktree_path: str = "",
    recorded_branch: str = "",
) -> bool:
    """True (fail closed) if a checkout directory or linked git worktree still exists."""
    candidate_paths: list[Path] = []
    worktree_root = getattr(repo, "worktree_root", "") or ""
    if worktree_root:
        candidate_paths.append(Path(worktree_root) / worktree_id)
    if recorded_worktree_path:
        candidate_paths.append(Path(recorded_worktree_path))
    for candidate in candidate_paths:
        try:
            if candidate.exists() or candidate.is_symlink():
                return True
        except OSError:
            return True
    index = history_index if history_index is not None else WorktreeHistoryIndex()
    census = index.anchor_census(str(repo.anchor))
    if census is None:
        return True  # census unavailable -> fail closed
    branches, active_paths = census
    checked_branches = {branch}
    if recorded_branch:
        norm = recorded_branch if recorded_branch.startswith("refs/") else f"refs/heads/{recorded_branch}"
        checked_branches.add(norm)
    if any(b in branches for b in checked_branches):
        return True
    for candidate in candidate_paths:
        try:
            resolved = str(candidate.resolve())
        except OSError:
            return True
        if resolved in active_paths or str(candidate) in active_paths:
            return True
    return False


def _branch_proves_pruned_child_safe(
    ref: str,
    config: cfg.Config,
    *,
    repo: cfg.RepoConfig,
    worktree_id: str,
    history_index: WorktreeHistoryIndex | None = None,
) -> bool | None:
    """Return ``True`` if the pruned child's branch exists, checkout is gone, and content is on upstream."""
    branch = f"refs/heads/worktree/{worktree_id}"
    upstream = f"{repo.remote}/{repo.default_branch}"
    try:
        ref_sig_before = child_branch_ref_sig(str(repo.anchor), worktree_id)
        with git_repository_environment.repository_identity_scope():
            # Check cheap branch existence first before running any worktree census.
            verify = git_ops.git(
                "rev-parse", "--verify", "--quiet", branch,
                cwd=repo.anchor, check=False,
            )
            if verify.returncode != 0:
                return None
            if _checkout_survives_for_pruned_child(
                worktree_id, branch, repo, history_index=history_index,
            ):
                return None
            from . import finalize as _finalize

            if _finalize._is_content_on_upstream(  # type: ignore[attr-defined]
                branch, upstream, cwd=repo.anchor,
            ):
                if child_branch_ref_sig(str(repo.anchor), worktree_id) != ref_sig_before:
                    return None  # branch ref moved during containment inspection
                return True
    except Exception:
        return None
    return None


def pruned_child_safe(
    claim: tracking_claims.ResourceClaim,
    config: cfg.Config,
    *,
    repo_for_project: Any,
    history_index: WorktreeHistoryIndex | None = None,
) -> bool | None:
    """Consult durable local evidence for an absent (pruned) same-machine child worktree."""
    parsed = tracking_claims.parse_claim_ref(claim.ref)
    if parsed is None:
        return None
    repo = repo_for_project(parsed.project, config)
    if repo is None:
        return None  # cannot verify checkout absence without resolving the child's repo
    index = history_index if history_index is not None else WorktreeHistoryIndex()
    branch = f"refs/heads/worktree/{parsed.worktree_id}"

    verdict, entry = _history_entry_for_pruned_child(
        claim.ref, config, history_index=index,
    )
    if verdict is True:
        recorded_path = (
            str(entry.get("worktree_path") or "").strip()
            if isinstance(entry, dict) else ""
        )
        recorded_branch = (
            str(entry.get("branch") or "").strip()
            if isinstance(entry, dict) else ""
        )
        # Verify absence of the child's actual checkout (including checkouts
        # outside worktree_root or on renamed/detached branches).
        if _checkout_survives_for_pruned_child(
            parsed.worktree_id,
            branch,
            repo,
            history_index=index,
            recorded_worktree_path=recorded_path,
            recorded_branch=recorded_branch,
        ):
            return None
        return True
    if verdict is False:
        return None  # explicit invalidation or unreadable ledger: do not fall back to branch
    return _branch_proves_pruned_child_safe(
        claim.ref,
        config,
        repo=repo,
        worktree_id=parsed.worktree_id,
        history_index=index,
    )
