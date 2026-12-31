"""Paired safe finalization, rehydration, and policy-gated dehydration helpers for ``WorktreesWorkspaceAuthority``."""

from __future__ import annotations

import logging
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .worktree_adapter import CommandRunner

log = logging.getLogger("agent-dispatch.core-v2.worktree-adapter")


def _parse_qualified_pair_ref(pair_ref: object) -> tuple[str, str, str] | None:
    """Parse ``<machine>/<project>/<worktree_id>`` into ``(machine, project, worktree_id)``."""
    if not isinstance(pair_ref, str):
        return None
    parts = [p.strip() for p in pair_ref.strip().split("/")]
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1], parts[2]


def _extract_record_machine(wt_obj: dict[str, Any]) -> str | None:
    for key in ("execution_machine", "machine"):
        val = wt_obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


class _WorktreesLifecycleMixin:
    """Mixin providing paired finalization, rehydration, and capability-gated dehydration."""

    if TYPE_CHECKING:
        _runner: CommandRunner
        _timeout_s: float
        _release_timeout_s: float
        _reconcile_timeout_s: float
        _capability_cache_ttl_s: float
        _capability_failure_cooldown_s: float
        _clock: Callable[[], float]
        _path_map: dict[tuple[str, str], str | None]
        _pair_map: dict[tuple[str, str], tuple[str, str, str, str | None, str | None] | None]
        _pair_map_runtime_key: tuple[Any, ...] | None
        _hydration_caps_cache: tuple[tuple[Any, ...], dict[str, bool], float] | None
        _no_pair: bool

        def _prefix(self) -> list[str]: ...
        def resolve_project(
            self, repo: str | None, *, timeout_budget_s: float | None = None,
        ) -> str: ...

    def _sync_pair_map_runtime(self) -> None:
        """Invalidate cached pair lookups whenever the selected agent-worktrees runtime changes."""
        from .worktree_adapter import _runtime_generation_key

        runtime_key = _runtime_generation_key(self._prefix())
        if self._pair_map_runtime_key != runtime_key:
            self._pair_map.clear()
            self._pair_map_runtime_key = runtime_key

    def _hydration_capabilities(
        self, project: str, *, timeout_budget_s: float | None = None,
    ) -> dict[str, bool]:
        """Discover explicit hydration CLI capabilities on the selected agent-worktrees runtime."""
        from .worktree_adapter import _extract_last_json_object, _runtime_generation_key

        prefix = self._prefix()
        runtime_key = _runtime_generation_key(prefix)
        now = self._clock()
        cached = self._hydration_caps_cache
        if cached is not None and cached[0] == runtime_key and now < cached[2]:
            return cached[1]
        eff_timeout = (
            min(self._reconcile_timeout_s, max(1.0, float(timeout_budget_s)))
            if timeout_budget_s is not None
            else self._reconcile_timeout_s
        )
        argv = [*prefix, "-p", project, "dehydrate", "--capabilities", "--json"]
        empty = {"automatic_paired_dehydrate": False, "paired_rehydrate": False}
        try:
            res = self._runner(argv, eff_timeout)
        except Exception:
            self._hydration_caps_cache = (
                runtime_key, empty, self._clock() + self._capability_failure_cooldown_s,
            )
            return empty
        payload = _extract_last_json_object(res.stdout or "")
        done_now = self._clock()
        if res.returncode == 0 and isinstance(payload, dict):
            caps = {
                "automatic_paired_dehydrate": payload.get("automatic_paired_dehydrate") is True,
                "paired_rehydrate": payload.get("paired_rehydrate") is True,
            }
            self._hydration_caps_cache = (
                runtime_key, caps, done_now + self._capability_cache_ttl_s,
            )
            return caps
        if res.returncode == 2:
            self._hydration_caps_cache = (
                runtime_key, empty, done_now + self._capability_cache_ttl_s,
            )
            return empty
        self._hydration_caps_cache = (
            runtime_key, empty, done_now + self._capability_failure_cooldown_s,
        )
        return empty

    def _supports_automatic_paired_dehydrate(
        self, project: str, *, timeout_budget_s: float | None = None,
    ) -> bool:
        """Return whether the selected agent-worktrees runtime advertises automatic_paired_dehydrate."""
        return self._hydration_capabilities(
            project, timeout_budget_s=timeout_budget_s,
        ).get("automatic_paired_dehydrate", False)

    def _read_exact_record_response(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> tuple[str, dict[str, Any] | None]:
        """Read exact worktree record, distinguishing ``ok``, ``missing``, and ``unavailable``."""
        from .worktree_adapter import _extract_last_json_object

        eff_timeout = (
            min(self._timeout_s, max(1.0, float(timeout_budget_s)))
            if timeout_budget_s is not None
            else self._timeout_s
        )
        rec_argv: Sequence[str] = [
            *self._prefix(), "-p", project, "record", "--worktree-id", worktree_id, "--json",
        ]
        try:
            rec_res = self._runner(rec_argv, eff_timeout)
        except Exception:
            return "unavailable", None
        rec_payload = _extract_last_json_object(rec_res.stdout or "")
        if rec_res.returncode == 0:
            wt_obj = rec_payload.get("worktree") if isinstance(rec_payload, dict) else None
            if isinstance(wt_obj, dict):
                return "ok", wt_obj
            return "unavailable", None
        err = rec_payload.get("error") if isinstance(rec_payload, dict) else None
        if isinstance(err, dict) and err.get("code") == "record-missing":
            return "missing", None
        return "unavailable", None

    def _read_exact_record_meta(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> dict[str, Any] | None:
        status, wt_obj = self._read_exact_record_response(
            project, worktree_id, timeout_budget_s=timeout_budget_s,
        )
        return wt_obj if status == "ok" else None

    def _lookup_paired_knowledge_sibling_status(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> tuple[str, tuple[str, str] | None]:
        """Classify pair state as ``paired``, ``unpaired``, ``missing``, ``unverified_pair``, or ``unknown``.

        Prefers the provider's canonical ``local_pair`` locality verification (which handles
        supported machine renames without comparing historical machine labels), falling back
        to exact qualified reciprocal verification only on older runtimes omitting ``local_pair``.
        """
        from .worktree_adapter import _extract_last_json_object

        self._sync_pair_map_runtime()
        cache_key = (project, worktree_id)
        started = self._clock()

        def _rem() -> float:
            if timeout_budget_s is None:
                return self._timeout_s
            left = float(timeout_budget_s) - max(0.0, self._clock() - started)
            return min(self._timeout_s, max(1.0, left)) if left > 0.0 else 0.0

        rec_timeout = _rem()
        if rec_timeout <= 0.0:
            return "unknown", None
        rec_state, wt_obj = self._read_exact_record_response(
            project, worktree_id, timeout_budget_s=rec_timeout,
        )
        if rec_state == "missing":
            return "missing", None

        # 1. Preferred path: provider-validated `local_pair` field (machine-rename aware).
        if rec_state == "ok" and wt_obj is not None and "local_pair" in wt_obj:
            local_pair = wt_obj.get("local_pair")
            if local_pair is None:
                return "unpaired", None
            if (
                isinstance(local_pair, dict)
                and local_pair.get("verified") is True
                and isinstance(local_pair.get("project"), str)
                and local_pair["project"].strip()
                and isinstance(local_pair.get("worktree_id"), str)
                and local_pair["worktree_id"].strip()
            ):
                pair = (local_pair["project"].strip(), local_pair["worktree_id"].strip())
                return "paired", pair
            return "unverified_pair", None

        # 2. Fallback for older runtimes omitting `local_pair`: inspect `pair_ref` from record/list.
        candidate = self._pair_map.get(cache_key)
        declared_pair = False
        if rec_state == "ok" and wt_obj is not None and "pair_ref" in wt_obj:
            if wt_obj.get("pair_kind") == "worktree" and wt_obj.get("pair_role") == "harness":
                declared_pair = True
                parsed = _parse_qualified_pair_ref(wt_obj.get("pair_ref"))
                if parsed is None:
                    return "unverified_pair", None
                pair_id = wt_obj.get("pair_id") if isinstance(wt_obj.get("pair_id"), str) else None
                candidate = (*parsed, pair_id, _extract_record_machine(wt_obj))
                self._pair_map[cache_key] = candidate
            else:
                self._pair_map[cache_key] = None
                return "unpaired", None
        elif candidate is None or candidate[4] is None:
            list_timeout = _rem()
            if list_timeout <= 0.0:
                return "unknown", None
            argv = [*self._prefix(), "-p", project, "list", "--all", "--json"]
            try:
                res = self._runner(argv, list_timeout)
            except Exception:
                return "unknown", None
            if res.returncode != 0:
                return "unknown", None
            payload = _extract_last_json_object(res.stdout or "")
            entries = payload.get("worktrees") if isinstance(payload, dict) else None
            if not isinstance(entries, list):
                return "unknown", None
            found_entry: dict[str, Any] | None = None
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                eid = entry.get("id")
                if not isinstance(eid, str) or not eid.strip():
                    continue
                cleaned_id = eid.strip()
                raw_path = entry.get("path")
                if isinstance(raw_path, str) and raw_path.strip():
                    self._path_map[(project, cleaned_id)] = raw_path.strip()
                if entry.get("pair_kind") == "worktree" and entry.get("pair_role") == "harness":
                    parsed = _parse_qualified_pair_ref(entry.get("pair_ref"))
                    if parsed is not None:
                        pair_id = entry.get("pair_id") if isinstance(entry.get("pair_id"), str) else None
                        entry_pair = (*parsed, pair_id, _extract_record_machine(entry))
                        self._pair_map[(project, cleaned_id)] = entry_pair
                if cleaned_id == worktree_id:
                    found_entry = entry
            if found_entry is None:
                return "unknown", None
            hyd_state = str(found_entry.get("hydration_state") or found_entry.get("hydration") or "").lower()
            if hyd_state == "dehydrated":
                self._path_map[(project, worktree_id)] = None
            has_pair_metadata = any(
                bool(found_entry.get(k)) for k in ("pair_id", "pair_role", "pair_kind", "pair_ref")
            )
            if found_entry.get("pair_kind") == "worktree" and found_entry.get("pair_role") == "harness":
                declared_pair = True
                candidate = self._pair_map.get(cache_key)
                if candidate is None:
                    if "pair_ref" not in found_entry and "local_pair" not in found_entry:
                        return "legacy_pair_unexported", None
                    return "unverified_pair", None
            elif not has_pair_metadata or found_entry.get("pair_kind") == "anchor" or found_entry.get("pair_role") == "knowledge":
                # Older agent-worktrees list --all --json emits pair_id/pair_role/pair_kind for
                # paired worktrees and omits pairing keys for unpaired worktrees.
                return "unpaired", None
            else:
                return "unverified_pair", None
        else:
            declared_pair = True

        if candidate is None:
            return ("unverified_pair" if declared_pair else "unknown"), None
        pair_machine, pair_project, pair_wt_id, expected_pair_id, harness_machine = candidate
        if not harness_machine or pair_machine.casefold() != harness_machine.casefold():
            return "unverified_pair", None
        ver_timeout = _rem()
        if ver_timeout <= 0.0:
            return "unknown", None
        companion = self._read_exact_record_meta(pair_project, pair_wt_id, timeout_budget_s=ver_timeout)
        if companion is None:
            return "unverified_pair", None
        comp_machine = _extract_record_machine(companion)
        if not comp_machine or comp_machine.casefold() != pair_machine.casefold():
            return "unverified_pair", None
        if companion.get("pair_kind") != "worktree" or companion.get("pair_role") != "knowledge":
            return "unverified_pair", None
        if expected_pair_id and companion.get("pair_id") != expected_pair_id:
            return "unverified_pair", None
        back_ref = _parse_qualified_pair_ref(companion.get("pair_ref"))
        if back_ref is None:
            return "unverified_pair", None
        back_machine, back_project, back_wt_id = back_ref
        if back_project != project or back_wt_id != worktree_id:
            return "unverified_pair", None
        if back_machine.casefold() != harness_machine.casefold():
            return "unverified_pair", None
        return "paired", (pair_project, pair_wt_id)

    def _lookup_paired_knowledge_sibling(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> tuple[str, str] | None:
        status, pair = self._lookup_paired_knowledge_sibling_status(
            project, worktree_id, timeout_budget_s=timeout_budget_s,
        )
        return pair if status == "paired" else None

    def _checkout_dir_exists(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Verify the authoritative checkout directory exists on disk before accepting not-dehydrated."""
        from .worktree_adapter import _extract_last_json_object

        started = self._clock()

        def _rem() -> float:
            if timeout_budget_s is None:
                return self._timeout_s
            left = float(timeout_budget_s) - max(0.0, self._clock() - started)
            return min(self._timeout_s, max(1.0, left)) if left > 0.0 else 0.0

        rec_timeout = _rem()
        if rec_timeout <= 0.0:
            return False
        rec_state, wt_obj = self._read_exact_record_response(
            project, worktree_id, timeout_budget_s=rec_timeout,
        )
        if rec_state == "missing":
            return False
        if rec_state == "ok" and isinstance(wt_obj, dict):
            raw_path = wt_obj.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                cleaned = raw_path.strip()
                self._path_map[(project, worktree_id)] = cleaned
                return Path(cleaned).is_dir()

        cached = self._path_map.get((project, worktree_id))
        if isinstance(cached, str) and cached.strip():
            return Path(cached.strip()).is_dir()

        list_timeout = _rem()
        if list_timeout <= 0.0:
            return False
        argv = [*self._prefix(), "-p", project, "list", "--all", "--json"]
        try:
            res = self._runner(argv, list_timeout)
        except Exception:
            return False
        if res.returncode != 0:
            return False
        payload = _extract_last_json_object(res.stdout or "")
        entries = payload.get("worktrees") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return False
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("id") != worktree_id:
                continue
            raw_path = entry.get("path")
            if isinstance(raw_path, str) and raw_path.strip():
                cleaned = raw_path.strip()
                self._path_map[(project, worktree_id)] = cleaned
                return Path(cleaned).is_dir()
            return False
        return False

    def _pair_members_already_finalized(
        self,
        project: str,
        worktree_id: str,
        pair_project: str,
        pair_wt_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Return True only when BOTH paired records already report ``status == 'finalized'``."""
        started = self._clock()

        def _rem() -> float:
            if timeout_budget_s is None:
                return self._timeout_s
            left = float(timeout_budget_s) - max(0.0, self._clock() - started)
            return min(self._timeout_s, max(1.0, left)) if left > 0.0 else 0.0

        h_timeout = _rem()
        if h_timeout <= 0.0:
            return False
        h_state, h_obj = self._read_exact_record_response(
            project, worktree_id, timeout_budget_s=h_timeout,
        )
        if h_state != "ok" or not isinstance(h_obj, dict) or h_obj.get("status") != "finalized":
            return False
        s_timeout = _rem()
        if s_timeout <= 0.0:
            return False
        s_state, s_obj = self._read_exact_record_response(
            pair_project, pair_wt_id, timeout_budget_s=s_timeout,
        )
        return s_state == "ok" and isinstance(s_obj, dict) and s_obj.get("status") == "finalized"

    def _run_rehydrate_status(
        self,
        project: str,
        worktree_id: str,
        *,
        paired: bool = False,
        timeout_budget_s: float | None = None,
    ) -> tuple[bool, bool]:
        """Return ``(ok, restored_from_dehydrated)`` for one ``rehydrate`` invocation."""
        from .worktree_adapter import _extract_last_json_object

        started = self._clock()

        def _rem() -> float:
            if timeout_budget_s is None:
                return self._release_timeout_s
            left = float(timeout_budget_s) - max(0.0, self._clock() - started)
            return min(self._release_timeout_s, max(1.0, left)) if left > 0.0 else 0.0

        argv = [*self._prefix(), "-p", project, "rehydrate", worktree_id]
        if paired:
            argv.append("--paired")
        argv.append("--json")
        eff_timeout = _rem()
        if eff_timeout <= 0.0:
            return False, False
        try:
            res = self._runner(argv, eff_timeout)
        except Exception:
            return False, False
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode == 0:
            already = isinstance(payload, dict) and payload.get("already") is True
            return True, not already
        if isinstance(payload, dict) and payload.get("code") == "not-dehydrated":
            rem_check = _rem()
            if rem_check <= 0.0:
                return False, False
            if self._checkout_dir_exists(project, worktree_id, timeout_budget_s=rem_check):
                return True, False
            return False, False
        return False, False

    def _run_rehydrate(
        self,
        project: str,
        worktree_id: str,
        *,
        paired: bool = False,
        timeout_budget_s: float | None = None,
    ) -> bool:
        ok, _restored = self._run_rehydrate_status(
            project, worktree_id, paired=paired, timeout_budget_s=timeout_budget_s,
        )
        return ok

    def rehydrate_workspace(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Restore a dehydrated workspace (and its paired sibling + pair preparation) before resume."""
        _ = task_id
        started = self._clock()

        def _remaining() -> float | None:
            if timeout_budget_s is None:
                return None
            return float(timeout_budget_s) - max(0.0, self._clock() - started)

        project = self.resolve_project(repo, timeout_budget_s=_remaining())
        rem_cap = _remaining()
        if rem_cap is not None and rem_cap <= 0.0:
            return False
        caps = self._hydration_capabilities(project, timeout_budget_s=rem_cap)
        if caps.get("paired_rehydrate"):
            rem_run = _remaining()
            if rem_run is not None and rem_run <= 0.0:
                return False
            return self._run_rehydrate(project, worktree_id, paired=True, timeout_budget_s=rem_run)
        # Fallback for older runtimes without ``rehydrate --paired``: inspect pair status BEFORE
        # calling ``rehydrate`` so a dehydrated paired harness on a rolled-back runtime is NEVER
        # partially restored without its sibling (preserving the obligation across retries/restarts).
        rem_pair = _remaining()
        if rem_pair is not None and rem_pair <= 0.0:
            return False
        pair_status, sibling = self._lookup_paired_knowledge_sibling_status(
            project, worktree_id, timeout_budget_s=rem_pair,
        )
        if pair_status == "unpaired":
            rem_main = _remaining()
            if rem_main is not None and rem_main <= 0.0:
                return False
            return self._run_rehydrate(project, worktree_id, paired=False, timeout_budget_s=rem_main)
        if pair_status == "legacy_pair_unexported":
            unresolved: set[tuple[str, str]] = getattr(self, "_unresolved_pair_rehydrate", set())
            self._unresolved_pair_rehydrate = unresolved
            if (
                (project, worktree_id) in unresolved
                or caps.get("automatic_paired_dehydrate")
            ):
                return False
            wt_path = self._path_map.get((project, worktree_id))
            if not wt_path or not Path(wt_path).is_dir():
                # Checkout is absent/dehydrated on a legacy runtime that cannot resolve its
                # paired sibling: refuse WITHOUT restoring the harness alone so retries and
                # restarts keep requiring full paired restoration.
                return False
            rem_main = _remaining()
            if rem_main is not None and rem_main <= 0.0:
                return False
            main_ok, restored_primary = self._run_rehydrate_status(
                project, worktree_id, paired=False, timeout_budget_s=rem_main,
            )
            if not main_ok or restored_primary:
                if restored_primary:
                    unresolved.add((project, worktree_id))
                return False
            return True
        if pair_status != "paired" or sibling is None:
            return False
        rem_main = _remaining()
        if rem_main is not None and rem_main <= 0.0:
            return False
        if not self._run_rehydrate(project, worktree_id, paired=False, timeout_budget_s=rem_main):
            return False
        rem_sib = _remaining()
        if rem_sib is not None and rem_sib <= 0.0:
            return False
        return self._run_rehydrate(sibling[0], sibling[1], paired=False, timeout_budget_s=rem_sib)

    def _run_paired_cleanup(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Physically remove a finalized harness+knowledge pair via ``cleanup --paired --json``."""
        from .worktree_adapter import _extract_last_json_object

        argv = [
            *self._prefix(),
            "-p",
            project,
            "cleanup",
            "--worktree-id",
            worktree_id,
            "--paired",
            "--json",
        ]
        eff_timeout = (
            min(self._release_timeout_s, max(1.0, float(timeout_budget_s)))
            if timeout_budget_s is not None
            else self._release_timeout_s
        )
        try:
            res = self._runner(argv, eff_timeout)
        except Exception:
            return False
        payload = _extract_last_json_object(res.stdout or "")
        if (
            res.returncode == 0
            and isinstance(payload, dict)
            and payload.get("ok") is True
            and (payload.get("removed") is True or payload.get("already_retired") is True)
        ):
            self._path_map.pop((project, worktree_id), None)
            self._pair_map.pop((project, worktree_id), None)
            return True
        return False

    @staticmethod
    def _finalize_retained_pair(res: subprocess.CompletedProcess[str]) -> bool:
        combined = f"{res.stderr or ''}\n{res.stdout or ''}".lower()
        return "leaving the paired checkout" in combined or "cleanup --worktree-id" in combined

    @staticmethod
    def _is_dehydrated_refusal(
        res: subprocess.CompletedProcess[str], payload: dict[str, Any] | None,
    ) -> bool:
        if isinstance(payload, dict):
            err_code = str(payload.get("error") or payload.get("code") or "").lower()
            if "dehydrat" in err_code:
                return True
        combined = f"{res.stderr or ''}\n{res.stdout or ''}".lower()
        return (
            "checkout-dehydrated" in combined
            or "is dehydrated" in combined
            or "rehydrate" in combined
        )

    def _run_safe_finalize(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
        allow_rehydrate: bool = True,
        allow_paired_retention: bool = False,
    ) -> bool:
        from .worktree_adapter import _extract_last_json_object

        started = self._clock()

        def _rem() -> float:
            if timeout_budget_s is None:
                return self._release_timeout_s
            left = float(timeout_budget_s) - max(0.0, self._clock() - started)
            return min(self._release_timeout_s, max(1.0, left)) if left > 0.0 else 0.0

        argv = [
            *self._prefix(),
            "-p",
            project,
            "finalize",
            "--worktree-id",
            worktree_id,
            "--json",
        ]
        eff_timeout = _rem()
        if eff_timeout <= 0.0:
            return False
        res = self._runner(argv, eff_timeout)
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode == 0:
            if not allow_paired_retention and self._finalize_retained_pair(res):
                return False
            if payload is None:
                if not allow_paired_retention:
                    self._path_map.pop((project, worktree_id), None)
                    self._pair_map.pop((project, worktree_id), None)
                return True
            if payload.get("success") is True or payload.get("status") in {
                "finalized",
                "cleaned",
                "removed",
            }:
                if not allow_paired_retention:
                    self._path_map.pop((project, worktree_id), None)
                    self._pair_map.pop((project, worktree_id), None)
                return True
        if isinstance(payload, dict) and payload.get("error") in {
            "not_found",
            "worktree_not_found",
            "already_finalized",
        }:
            if not allow_paired_retention:
                self._path_map.pop((project, worktree_id), None)
                self._pair_map.pop((project, worktree_id), None)
            return True
        if allow_rehydrate and self._is_dehydrated_refusal(res, payload):
            rem_reh = _rem()
            if rem_reh > 0.0 and self._run_rehydrate(project, worktree_id, timeout_budget_s=rem_reh):
                rem_retry = _rem()
                if rem_retry > 0.0:
                    return self._run_safe_finalize(
                        project,
                        worktree_id,
                        timeout_budget_s=rem_retry,
                        allow_rehydrate=False,
                        allow_paired_retention=allow_paired_retention,
                    )
        return False

    def release_workspace(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Safely finalize and physically release a managed workspace (including paired -k sibling).

        Never passes ``--abandon`` or Dispatch-closeout ``--dispatch-task-id``
        flags (which forbid ``--worktree-id``): if ``agent-worktrees`` refuses
        due to unmerged work, open PRs, or active obligations, returns ``False``
        so the cleanup record is retained. For worktree-paired harnesses,
        ``finalize`` deliberately leaves checkouts and branches in place until
        both members are finalized and ``cleanup --worktree-id <harness> --paired``
        confirms physical removal; the cleanup obligation is retained until then.
        """
        _ = task_id
        started = self._clock()

        def _remaining() -> float | None:
            if timeout_budget_s is None:
                return None
            return float(timeout_budget_s) - max(0.0, self._clock() - started)

        project = self.resolve_project(repo, timeout_budget_s=_remaining())
        rem_pair = _remaining()
        if rem_pair is not None and rem_pair <= 0.0:
            return False
        pair_status, sibling = self._lookup_paired_knowledge_sibling_status(
            project, worktree_id, timeout_budget_s=rem_pair,
        )
        if pair_status in {"unverified_pair", "legacy_pair_unexported"}:
            return False
        if pair_status == "paired" and sibling is not None:
            pair_project, pair_wt_id = sibling
            rem_fin_check = _remaining()
            if rem_fin_check is not None and rem_fin_check <= 0.0:
                return False
            already_finalized = self._pair_members_already_finalized(
                project,
                worktree_id,
                pair_project,
                pair_wt_id,
                timeout_budget_s=rem_fin_check,
            )
            if not already_finalized:
                rem_sib = _remaining()
                if rem_sib is not None and rem_sib <= 0.0:
                    return False
                if not self._run_safe_finalize(
                    pair_project, pair_wt_id, timeout_budget_s=rem_sib, allow_paired_retention=True,
                ):
                    return False
                rem_har = _remaining()
                if rem_har is not None and rem_har <= 0.0:
                    return False
                if not self._run_safe_finalize(
                    project, worktree_id, timeout_budget_s=rem_har, allow_paired_retention=True,
                ):
                    return False
            rem_clean = _remaining()
            if rem_clean is not None and rem_clean <= 0.0:
                return False
            return self._run_paired_cleanup(project, worktree_id, timeout_budget_s=rem_clean)

        rem_fin = _remaining()
        if rem_fin is not None and rem_fin <= 0.0:
            return False
        return self._run_safe_finalize(
            project, worktree_id, timeout_budget_s=rem_fin, allow_paired_retention=False,
        )

    def _run_safe_dehydrate(
        self,
        project: str,
        worktree_id: str,
        *,
        timeout_budget_s: float | None = None,
    ) -> bool:
        from .worktree_adapter import _extract_last_json_object

        argv = [
            *self._prefix(),
            "-p",
            project,
            "dehydrate",
            worktree_id,
            "--automatic",
            "--paired",
            "--json",
        ]
        eff_timeout = (
            min(self._release_timeout_s, max(1.0, float(timeout_budget_s)))
            if timeout_budget_s is not None
            else self._release_timeout_s
        )
        res = self._runner(argv, eff_timeout)
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode == 0 and isinstance(payload, dict):
            main_ok = (
                payload.get("complete") is True
                or payload.get("success") is True
                or payload.get("already") is True
                or payload.get("state") == "dehydrated"
            )
            paired_obj = payload.get("paired")
            if isinstance(paired_obj, dict):
                pair_ok = (
                    paired_obj.get("complete") is True
                    or paired_obj.get("success") is True
                    or paired_obj.get("already") is True
                    or paired_obj.get("state") == "dehydrated"
                )
                return bool(main_ok and pair_ok)
            return bool(main_ok)
        if isinstance(payload, dict) and payload.get("error") in {
            "not_found",
            "worktree_not_found",
            "already_dehydrated",
        }:
            return True
        return False

    def dehydrate_workspace(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Policy-gated, pair-aware dehydration of a clean, parked suspended worktree."""
        _ = task_id
        started = self._clock()

        def _remaining() -> float | None:
            if timeout_budget_s is None:
                return None
            return float(timeout_budget_s) - max(0.0, self._clock() - started)

        project = self.resolve_project(repo, timeout_budget_s=_remaining())
        rem_cap = _remaining()
        if rem_cap is not None and rem_cap <= 0.0:
            return False
        if not self._supports_automatic_paired_dehydrate(project, timeout_budget_s=rem_cap):
            log.info(
                "Skipping automatic paired dehydration for %s/%s: selected agent-worktrees runtime "
                "does not advertise automatic_paired_dehydrate",
                project,
                worktree_id,
            )
            return False
        rem_main = _remaining()
        if rem_main is not None and rem_main <= 0.0:
            return False
        return self._run_safe_dehydrate(project, worktree_id, timeout_budget_s=rem_main)
