"""Bulk joint cleanup orchestration for finalized paired checkouts (#16130)."""

from __future__ import annotations

import argparse
import os
import re
from pathlib import Path
from typing import Any

import yaml

from . import config as cfg
from . import output, paired_cleanup, paired_cleanup_state, tracking
from .checkout_hydration_catalog import (
    CATALOG_DIRNAME,
    CatalogIndex,
    _key as _catalog_key,
    catalog_index,
    entry_for_checkout,
    is_dehydrated,
)

_DEFAULT_LIST_RECORDS = tracking.list_records
_DEFAULT_ABSENT = paired_cleanup_state.absent
_MAX_FAST_HEADER_BYTES = 256 * 1024
_PLAIN_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_FAST_HEADER_KEYS = frozenset({
    "status",
    "kind",
    "worktree_path",
    "worktree_id",
    "pair_id",
    "pair_role",
    "pair_kind",
    "pair_ref",
    "dispatch_attempt",
    "hydration",
})
_FALLBACK_IF_PRESENT_KEYS = frozenset({"hydration", "dispatch_attempt"})


def _norm(name: str) -> str:
    return name.casefold() if os.name == "nt" else name


def _has_indented_continuation(lines: list[str], idx: int) -> bool:
    next_idx = idx + 1
    total = len(lines)
    while next_idx < total:
        stripped = lines[next_idx].strip()
        if not stripped or stripped.startswith("#"):
            next_idx += 1
            continue
        return lines[next_idx][:1] in {" ", "\t"}
    return False


def _is_closed_single_line_value(val: str) -> bool:
    """True only when *val* is a self-contained single-line YAML value that cannot
    consume subsequent column-0 lines (rejects multiline quotes, flow collections,
    block scalars, and tags/anchors)."""
    if not val or val in {"{}", "[]"}:
        return True
    first = val[0]
    if first in {"|", ">", "{", "[", "!", "&", "*"}:
        return False
    if first == '"':
        escaped = False
        for pos in range(1, len(val)):
            ch = val[pos]
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                tail = val[pos + 1 :].strip()
                return not tail or tail.startswith("#")
        return False
    if first == "'":
        pos = 1
        end = len(val)
        while pos < end:
            if val[pos] == "'":
                if pos + 1 < end and val[pos + 1] == "'":
                    pos += 2
                    continue
                tail = val[pos + 1 :].strip()
                return not tail or tail.startswith("#")
            pos += 1
        return False
    return True


def _indented_line_safe(line: str) -> bool:
    """Reject multiline quotes/flow/block values inside indented blocks."""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return True
    if stripped.startswith("- "):
        stripped = stripped[2:].lstrip()
        if not stripped:
            return True
    elif stripped == "-":
        return True
    if stripped[0] in {"'", '"', "{", "[", "|", ">"}:
        return _is_closed_single_line_value(stripped)
    colon = stripped.find(":")
    if colon > 0 and (colon + 1 == len(stripped) or stripped[colon + 1] in {" ", "\t"}):
        return _is_closed_single_line_value(stripped[colon + 1 :].strip())
    return True


def _fast_header(path: Path, stat_result: os.stat_result | None = None) -> dict[str, str] | None:
    """Extract plain top-level tracking scalars without YAML parsing; None falls back."""
    try:
        if stat_result is None:
            if path.is_symlink():
                return None
            st = path.stat()
        else:
            st = stat_result
        if st.st_size <= 0 or st.st_size > _MAX_FAST_HEADER_BYTES:
            return None
        raw = path.read_bytes()
    except OSError:
        return None
    if b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if tracking._ILLEGAL_CTRL_RE.search(text) is not None:
        return None
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    stripped = text.lstrip()
    if (
        not stripped
        or stripped[0] in {"{", "[", "%", "!"}
        or stripped.startswith("---")
        or "\n---" in text
        or "\n..." in text
        or text.startswith("<<:")
        or "\n<<:" in text
    ):
        return None

    lines = text.split("\n")
    fields: dict[str, str] = {}
    saw_first_content = False
    for idx, raw_line in enumerate(lines):
        line = raw_line[:-1] if raw_line.endswith("\r") else raw_line
        if not line or not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[0] in {" ", "\t"}:
            if not saw_first_content or not _indented_line_safe(line):
                # Indented top-level mapping or multiline construct: fall back.
                return None
            continue
        saw_first_content = True
        colon = line.find(":")
        if colon <= 0:
            return None
        key = line[:colon]
        if not _PLAIN_KEY_RE.fullmatch(key):
            # Quoted or complex top-level key: fall back to full YAML loader.
            return None
        val = line[colon + 1 :].strip()
        if not _is_closed_single_line_value(val):
            # Multiline quoted/block/flow value (even on an ignored field): fall back.
            return None
        if key not in _FAST_HEADER_KEYS:
            continue
        if key in fields:
            return None
        indented_next = _has_indented_continuation(lines, idx)
        if key in _FALLBACK_IF_PRESENT_KEYS:
            if val in {"null", "~", "None", "{}", "[]"} and not indented_next:
                fields[key] = ""
                continue
            if val == "" and not indented_next:
                fields[key] = ""
                continue
            # Nonempty dispatch_attempt/hydration (including incomplete opaque mappings)
            # must be parsed by the full loader so selection matches exactly.
            return None
        if indented_next:
            # Indented continuation after a scalar (empty or nonempty): fall back.
            return None
        if val == "":
            fields[key] = ""
            continue
        if val[0] in {"&", "*", "|", ">", "!", "{", "["}:
            return None
        if val[0] == '"':
            if len(val) < 2 or val[-1] != '"':
                return None
            inner = val[1:-1]
            if "\\" in inner or '"' in inner:
                return None
            val = inner
        elif val[0] == "'":
            if len(val) < 2 or val[-1] != "'":
                return None
            inner = val[1:-1]
            if "'" in inner:
                return None
            val = inner
        else:
            if val.startswith("#") or " #" in val or "\t#" in val:
                return None
            if val in {"null", "~", "None"}:
                val = ""
        fields[key] = val
    return fields if fields else None


class _CleanupScanCache:
    """Per-invocation O(1) directory, dehydration, and companion-receipt lookup cache."""

    def __init__(self, tracking_path: Path, receipt_names: frozenset[str]) -> None:
        self._tracking_path = tracking_path
        self._receipt_names = receipt_names
        self._dir_cache: dict[
            str,
            tuple[frozenset[str], frozenset[str], CatalogIndex | None, frozenset[str]] | None,
        ] = {}
        self._comp_cache: dict[
            str, tuple[Path, dict[str, tuple[Path, os.stat_result | None]], frozenset[str]] | None
        ] = {}

    def checkout_absent_not_dehydrated(self, worktree_path: str, worktree_id: str) -> bool:
        if not worktree_path or not worktree_id:
            return False
        path = Path(worktree_path)
        if not path.is_absolute() or not path.name or _norm(path.name) != _norm(worktree_id):
            return False
        parent = path.parent
        key = _norm(str(parent))
        if key not in self._dir_cache:
            self._dir_cache[key] = self._scan_worktree_parent(parent)
        entry = self._dir_cache[key]
        if entry is None:
            return False
        present, dehydrated, index, unreadable_keys = entry
        name = _norm(path.name)
        if name in present or _norm(f"{worktree_id}.json") in dehydrated:
            return False
        if index is not None:
            if _catalog_key(path) in index.claims:
                return False
            if unreadable_keys and _catalog_key(entry_for_checkout(path)) in unreadable_keys:
                return False
        return True

    @staticmethod
    def _scan_worktree_parent(
        parent: Path,
    ) -> tuple[frozenset[str], frozenset[str], CatalogIndex | None, frozenset[str]] | None:
        try:
            with os.scandir(parent) as it:
                present = frozenset(_norm(item.name) for item in it)
        except FileNotFoundError:
            return frozenset(), frozenset(), None, frozenset()
        except OSError:
            return None
        dehyd_dir = parent / CATALOG_DIRNAME
        try:
            with os.scandir(dehyd_dir) as it:
                dehydrated = frozenset(_norm(item.name) for item in it)
        except FileNotFoundError:
            dehydrated = frozenset()
        except OSError:
            return None
        if not dehydrated:
            return present, dehydrated, None, frozenset()
        index = catalog_index(parent)
        if index.directory_unreadable:
            return None
        unreadable_keys = frozenset(_catalog_key(item) for item in index.unreadable)
        return present, dehydrated, index, unreadable_keys

    def companion_info(
        self, project: str,
    ) -> tuple[Path, dict[str, tuple[Path, os.stat_result | None]], frozenset[str]] | None:
        if project in self._comp_cache:
            return self._comp_cache[project]
        if not cfg._PROJECT_NAME_RE.fullmatch(project):
            self._comp_cache[project] = None
            return None
        try:
            comp_dir = cfg.project_dir(project) / "worktrees"
            yamls: dict[str, tuple[Path, os.stat_result | None]] = {}
            receipts: set[str] = set()
            windows = os.name == "nt"
            with os.scandir(comp_dir) as it:
                for item in it:
                    name = item.name
                    low = _norm(name)
                    if low.endswith(".paired-cleanup.json"):
                        receipts.add(low)
                        continue
                    if not low.endswith(".yaml"):
                        continue
                    if item.is_symlink():
                        yamls[low] = (Path(item.path), None)
                        continue
                    st: os.stat_result | None = None
                    try:
                        st = item.stat(follow_symlinks=not windows)
                    except OSError:
                        st = None
                    yamls[low] = (Path(item.path), st)
        except OSError:
            self._comp_cache[project] = None
            return None
        result = (comp_dir, yamls, frozenset(receipts))
        self._comp_cache[project] = result
        return result

    def is_fast_absent_paired_tombstone(
        self, hdr: dict[str, str], yaml_stem: str,
    ) -> bool:
        """True only when both members are positively finalized/archived, absent,
        non-dehydrated, and have no .paired-cleanup.json receipt."""
        if (
            hdr.get("status") != "finalized"
            or hdr.get("pair_kind") != "worktree"
            or hdr.get("pair_role") not in {"harness", "knowledge"}
            or not hdr.get("pair_id")
            or not hdr.get("pair_ref")
            or hdr.get("hydration")
        ):
            return False
        wt_id = hdr.get("worktree_id") or yaml_stem
        if not self.checkout_absent_not_dehydrated(hdr.get("worktree_path", ""), wt_id):
            return False
        ref = tracking.parse_claim_ref(hdr["pair_ref"])
        if ref is None or not ref.is_qualified or not ref.project or not ref.worktree_id:
            return False
        comp = self.companion_info(ref.project)
        if comp is None:
            return False
        _comp_dir, comp_yamls, comp_receipts = comp
        if hdr["pair_role"] == "harness":
            if _norm(f"{wt_id}.paired-cleanup.json") in self._receipt_names:
                return False
        else:
            if _norm(f"{ref.worktree_id}.paired-cleanup.json") in comp_receipts:
                return False
        sib_entry = comp_yamls.get(_norm(f"{ref.worktree_id}.yaml"))
        if sib_entry is None:
            return True
        sib_path, sib_stat = sib_entry
        if sib_stat is None:
            return False
        sib_hdr = _fast_header(sib_path, sib_stat)
        if sib_hdr is None:
            return False
        sib_id = sib_hdr.get("worktree_id") or ref.worktree_id
        return (
            sib_hdr.get("status") in {"finalized", "archived"}
            and not sib_hdr.get("hydration")
            and self.checkout_absent_not_dehydrated(sib_hdr.get("worktree_path", ""), sib_id)
        )


def _scan_tracking_dir(
    tracking_path: Path,
) -> tuple[list[tuple[Path, os.stat_result | None]], frozenset[str]]:
    entries: list[tuple[str, Path, os.stat_result | None]] = []
    receipts: set[str] = set()
    windows = os.name == "nt"
    try:
        with os.scandir(tracking_path) as it:
            for item in it:
                name = item.name
                low = _norm(name)
                if low.endswith(".paired-cleanup.json"):
                    receipts.add(low)
                    continue
                if not low.endswith(".yaml"):
                    continue
                st: os.stat_result | None = None
                try:
                    if windows:
                        if not item.is_symlink():
                            st = item.stat(follow_symlinks=False)
                    else:
                        st = item.stat(follow_symlinks=True)
                except OSError:
                    st = None
                entries.append((name, Path(item.path), st))
    except OSError:
        return [], frozenset()
    entries.sort(key=lambda row: row[0])
    return [(path, st) for _name, path, st in entries], frozenset(receipts)


def _can_use_fast_scan() -> bool:
    return (
        tracking.list_records is _DEFAULT_LIST_RECORDS
        and paired_cleanup_state.absent is _DEFAULT_ABSENT
        and getattr(tracking.load_record, "__module__", "").endswith(".tracking")
    )


def list_unpaired_cleanup_records(tracking_path: Path) -> list[tracking.WorktreeRecord]:
    """Load non-archived, non-managed, non-tombstone records for unpaired ``cleanup``."""
    companion_dirs: dict[str, Path] = {}
    if not _can_use_fast_scan():
        return [
            r for r in tracking.list_records(tracking_path)
            if r.kind not in tracking.MANAGED_KINDS
            and r.status != "archived"
            and r.dispatch_attempt is None
            and not is_retired_paired_tombstone(r, companion_dirs)
        ]
    yaml_entries, receipt_names = _scan_tracking_dir(tracking_path)
    if not yaml_entries:
        return []
    cache = _CleanupScanCache(tracking_path, receipt_names)
    kept: list[tracking.WorktreeRecord] = []
    reporting_context = None
    for yaml_file, stat_result in yaml_entries:
        hdr = _fast_header(yaml_file, stat_result)
        if hdr is not None:
            if (
                hdr.get("status") == "archived"
                or hdr.get("kind", "user") in tracking.MANAGED_KINDS
                or cache.is_fast_absent_paired_tombstone(hdr, yaml_file.stem)
            ):
                continue
        try:
            rec = tracking.load_record(
                yaml_file, copy_result=True, reporting_context=reporting_context,
                stat_result=stat_result,
            )
            reporting_context = rec._reporting_context
        except Exception:
            continue
        if (
            rec.kind in tracking.MANAGED_KINDS
            or rec.status == "archived"
            or rec.dispatch_attempt is not None
            or is_retired_paired_tombstone(rec, companion_dirs)
        ):
            continue
        kept.append(rec)
    return kept


def list_paired_cleanup_candidates(tracking_path: Path) -> list[tracking.WorktreeRecord]:
    """Load paired harness candidates for bulk ``cleanup --clean --paired``."""
    companion_dirs: dict[str, Path] = {}
    if not _can_use_fast_scan():
        return [
            rec for rec in tracking.list_records(tracking_path)
            if rec.is_paired
            and rec.pair_role == "harness"
            and rec.pair_kind == "worktree"
            and rec.kind not in tracking.MANAGED_KINDS
            and rec.status != "archived"
            and (rec.dispatch_attempt is None or rec.status == "finalized")
            and not _is_historically_absent_pair(rec, tracking_path, companion_dirs)
        ]
    yaml_entries, receipt_names = _scan_tracking_dir(tracking_path)
    if not yaml_entries:
        return []
    cache = _CleanupScanCache(tracking_path, receipt_names)
    kept: list[tracking.WorktreeRecord] = []
    reporting_context = None
    for yaml_file, stat_result in yaml_entries:
        hdr = _fast_header(yaml_file, stat_result)
        if hdr is not None:
            status = hdr.get("status", "")
            if (
                status == "archived"
                or hdr.get("kind", "user") in tracking.MANAGED_KINDS
                or hdr.get("pair_role") != "harness"
                or hdr.get("pair_kind") != "worktree"
                or not hdr.get("pair_id")
                or not hdr.get("pair_ref")
                or cache.is_fast_absent_paired_tombstone(hdr, yaml_file.stem)
            ):
                continue
        try:
            rec = tracking.load_record(
                yaml_file, copy_result=False, reporting_context=reporting_context,
                stat_result=stat_result,
            )
            reporting_context = rec._reporting_context
        except Exception:
            continue
        if (
            not rec.is_paired
            or rec.pair_role != "harness"
            or rec.pair_kind != "worktree"
            or rec.kind in tracking.MANAGED_KINDS
            or rec.status == "archived"
            or (rec.dispatch_attempt is not None and rec.status != "finalized")
            or _is_historically_absent_pair(rec, tracking_path, companion_dirs)
        ):
            continue
        kept.append(rec)
    return kept


def requires_joint_paired_cleanup(rec: tracking.WorktreeRecord) -> bool:
    """True when *rec* is a non-anchor paired worktree that must use ``--paired``."""
    return bool(
        any((rec.pair_id, rec.pair_role, rec.pair_ref, rec.pair_kind))
        and not (rec.pair_kind == "anchor" and rec.pair_role == "harness")
    )


def is_retired_paired_tombstone(
    rec: tracking.WorktreeRecord,
    companion_dirs: dict[str, Path],
) -> bool:
    """True for a completed or fully-absent finalized non-anchor paired tombstone.

    Paired records retain ``status: finalized`` after retirement instead of
    becoming ``archived``. Suppress only records whose pair has completed joint
    cleanup or whose sibling checkout is also absent (preserving absent
    finalized harnesses that still have an extant companion so unpaired
    ``cleanup`` keeps showing ``--paired`` recovery guidance).
    """
    if (
        not requires_joint_paired_cleanup(rec)
        or rec.status != "finalized"
        or is_dehydrated(rec)
        or not rec.worktree_path
    ):
        return False
    try:
        if not paired_cleanup_state.absent(rec.worktree_path):
            return False
        ref = rec.pair_claim_ref
        if ref is None or not ref.is_qualified or not ref.project:
            return False
        comp_dir = companion_dirs.get(ref.project)
        if comp_dir is None:
            comp_dir = cfg.project_dir(ref.project) / "worktrees"
            companion_dirs[ref.project] = comp_dir
        if not comp_dir.is_dir():
            return False
        sibling_yaml = comp_dir / f"{ref.worktree_id}.yaml"
        if sibling_yaml.is_symlink():
            return False
        harness_receipt = (
            paired_cleanup_state.journal_path(rec)
            if rec.pair_role == "harness"
            else comp_dir / f"{ref.worktree_id}.paired-cleanup.json"
        )
        if not sibling_yaml.exists():
            return not (harness_receipt.exists() or harness_receipt.is_symlink())
        sibling = tracking.load_record(sibling_yaml, copy_result=False)
        if paired_cleanup_state.completed_history(rec, sibling):
            return True
        if harness_receipt.exists() or harness_receipt.is_symlink():
            return False
        return (
            sibling.status in {"finalized", "archived"}
            and not is_dehydrated(sibling)
            and bool(sibling.worktree_path)
            and paired_cleanup_state.absent(sibling.worktree_path)
        )
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return False


def unpaired_pair_skip_reason(rec: tracking.WorktreeRecord) -> str | None:
    """Return an actionable skip reason for an extant paired worktree under unpaired cleanup."""
    if not requires_joint_paired_cleanup(rec):
        return None
    pair_ref = rec.pair_claim_ref
    if rec.pair_role == "knowledge":
        if pair_ref is not None and pair_ref.project and pair_ref.worktree_id:
            return (
                f"paired checkout requires joint cleanup "
                f"(Next step: run 'agent-worktrees --project {pair_ref.project} cleanup "
                f"--worktree-id {pair_ref.worktree_id} --paired' or "
                f"'agent-worktrees --project {pair_ref.project} cleanup --clean --paired')"
            )
        return (
            "paired checkout requires joint cleanup "
            "(Next step: run 'agent-worktrees --project <harness-repo> cleanup --clean --paired')"
        )
    return (
        f"paired checkout requires joint cleanup "
        f"(Next step: run 'agent-worktrees --project {rec.repo} cleanup "
        f"--worktree-id {rec.worktree_id} --paired' or "
        f"'agent-worktrees --project {rec.repo} cleanup --clean --paired')"
    )


def selected_worktree_ids(args: argparse.Namespace) -> list[str]:
    """Normalize ``args.worktree_id`` (string, list, or None) to ordered unique IDs.

    Raises ``ValueError`` if any supplied selector is blank.
    """
    raw = getattr(args, "worktree_id", None)
    if raw is None:
        return []
    values: list[object] = [raw] if isinstance(raw, str) else list(raw)
    seen: set[str] = set()
    ordered: list[str] = []
    for item in values:
        token = str(item).strip() if item is not None else ""
        if not token:
            raise ValueError("--worktree-id cannot be blank")
        if token not in seen:
            seen.add(token)
            ordered.append(token)
    return ordered


def _is_historically_absent_pair(
    rec: tracking.WorktreeRecord,
    tdir: Path,
    companion_dirs: dict[str, Path],
) -> bool:
    """Return True for a finalized historical pair with neither checkout on disk and no receipt.

    Bulk ``cleanup --clean --paired`` should not re-scan hundreds of already-gone
    pre-receipt finalized records on every pass. Any pair with an extant harness
    checkout, an extant (orphaned) companion checkout, a journal/completed receipt,
    an unfinalized companion, a missing companion registry, or an unreadable
    path/record stays in scope so ``reap_pair`` reports its per-pair refusal
    without aborting healthy pairs.
    """
    if rec.status != "finalized" or is_dehydrated(rec):
        return False
    try:
        if not rec.worktree_path or not paired_cleanup_state.absent(rec.worktree_path):
            return False
        receipt = tdir / f"{rec.worktree_id}.paired-cleanup.json"
        if receipt.exists() or receipt.is_symlink():
            return False
        ref = rec.pair_claim_ref
        if ref is None or not ref.is_qualified or not ref.project:
            return False
        comp_dir = companion_dirs.get(ref.project)
        if comp_dir is None:
            comp_dir = cfg.project_dir(ref.project) / "worktrees"
            companion_dirs[ref.project] = comp_dir
        if not comp_dir.is_dir():
            return False
        sibling_yaml = comp_dir / f"{ref.worktree_id}.yaml"
        if sibling_yaml.is_symlink():
            return False
        if not sibling_yaml.exists():
            return True
        sibling = tracking.load_record(sibling_yaml, copy_result=False)
        return (
            sibling.status in {"finalized", "archived"}
            and not is_dehydrated(sibling)
            and bool(sibling.worktree_path)
            and paired_cleanup_state.absent(sibling.worktree_path)
        )
    except (OSError, ValueError, TypeError, AttributeError, yaml.YAMLError):
        return False


def _candidate_pair_ids() -> list[str]:
    """Ordered harness worktree IDs eligible to attempt joint cleanup in this project."""
    tdir = cfg.tracking_dir()
    eligible = list_paired_cleanup_candidates(tdir)
    eligible.sort(key=lambda rec: (rec.started_at or "", rec.worktree_id))
    return [rec.worktree_id for rec in eligible]


def handle_paired_cleanup(args: argparse.Namespace, worktree_ids: list[str]) -> int:
    """Validate flags and run single or bulk joint paired cleanup."""
    if getattr(args, "automatic", False):
        return output._json_error("--paired forbids --automatic", 2)
    if getattr(args, "force", False):
        return output._json_error("joint cleanup does not accept --force", 2)
    if getattr(args, "reconcile_prs", False):
        return output._json_error(
            "joint cleanup does not accept --reconcile-prs; refresh both members' PR state before retrying",
            2,
        )
    clean_all = bool(getattr(args, "clean", False))
    if clean_all and worktree_ids:
        return output._json_error("--paired accepts either --clean or --worktree-id, not both", 2)
    if not clean_all and not worktree_ids:
        return output._json_error("--paired requires --clean or --worktree-id", 2)

    include_unused = bool(getattr(args, "include_unused", False))
    include_conversations = bool(getattr(args, "include_conversations", False))
    json_out = bool(getattr(args, "json", False))

    # Preserve the exact single-item envelope for one explicit --worktree-id.
    if len(worktree_ids) == 1 and not clean_all:
        wid = worktree_ids[0]
        payload = paired_cleanup.reap_pair(
            wid,
            include_unused=include_unused,
            include_conversations=include_conversations,
        )
        if json_out:
            output._json_output(payload)
        else:
            print(payload["reason"] or f"{wid}: pair removed")
        return 0 if payload["ok"] else 1

    candidates = worktree_ids if worktree_ids else _candidate_pair_ids()
    removed: list[dict[str, Any]] = []
    already_retired: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for wid in candidates:
        outcome = paired_cleanup.reap_pair(
            wid,
            include_unused=include_unused,
            include_conversations=include_conversations,
        )
        if outcome.get("ok") and outcome.get("removed"):
            removed.append({
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair removed",
            })
        elif outcome.get("ok") and outcome.get("already_retired"):
            already_retired.append({
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair already retired",
            })
        elif outcome.get("removed") or outcome.get("partial_removal"):
            entry: dict[str, Any] = {
                "worktree_id": wid,
                "removed": bool(outcome.get("removed")),
                "partial_removal": bool(outcome.get("partial_removal")),
                "reason": outcome.get("reason") or "checkouts partially or fully removed; completion incomplete",
            }
            warnings = list(outcome.get("warnings") or [])
            if warnings:
                entry["warnings"] = warnings
            failed.append(entry)
        else:
            entry = {
                "worktree_id": wid,
                "reason": outcome.get("reason") or "pair not admitted for joint cleanup",
            }
            warnings = list(outcome.get("warnings") or [])
            if warnings:
                entry["warnings"] = warnings
            skipped.append(entry)

    # Project-wide --clean --paired expects busy/unfinalized pairs to be skipped,
    # but any post-removal incomplete failure fails the pass. Explicit multi-ID
    # selection also fails if any requested ID was skipped.
    ok = (len(failed) == 0) if clean_all else (len(failed) == 0 and len(skipped) == 0)
    result: dict[str, Any] = {
        "ok": ok,
        "mode": "bulk-paired",
        "removed": removed,
        "already_retired": already_retired,
        "skipped": skipped,
        "failed": failed,
        "removed_count": len(removed),
        "already_retired_count": len(already_retired),
        "skipped_count": len(skipped),
        "failed_count": len(failed),
    }
    if json_out:
        output._json_output(result)
        return 0 if ok else 1

    if not candidates:
        print("No paired worktrees to clean.")
        return 0
    for item in removed:
        print(f"  removed {item['worktree_id']}: {item['reason']}")
    for item in already_retired:
        print(f"  already retired {item['worktree_id']}: {item['reason']}")
    for item in skipped:
        print(f"  skipped {item['worktree_id']}: {item['reason']}")
    for item in failed:
        stage = (
            "partial checkout removal; incomplete"
            if item.get("partial_removal") and not item.get("removed")
            else "checkouts removed; incomplete"
        )
        print(f"  failed {item['worktree_id']} ({stage}): {item['reason']}")
    summary = (
        f"Paired cleanup: {len(removed)} removed, "
        f"{len(already_retired)} already retired, {len(skipped)} skipped"
    )
    if failed:
        summary += f", {len(failed)} failed"
    print(f"{summary}.")
    return 0 if ok else 1
