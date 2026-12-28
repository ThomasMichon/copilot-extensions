"""PickerScreen mixin for checkout dehydration controls (Phase 5, #13785)."""

from __future__ import annotations

import time
from typing import Any

from ... import picker_review
from .. import context as _context
from . import hydration_controls
from .engine_dialogs import SubMenuScreen

_SUBMENU_GROUPS: dict[str, int] = {
    "Open": 0, "Resume": 0, "Restore": 0, "Launch in new window": 0,
    "Stop": 1, "Repair": 1, "Reclaim": 1, "Dispose hosted session": 1,
    "Messages": 2, "Sessions": 2, "Doctor": 2,
    "Sync": 4, "Cleanup": 4, "Finalize": 4,
    "Dehydrate": 4, "Rehydrate": 4, "Reconcile hydration": 4,
    "Hold dehydration": 4, "Clear dehydration hold": 4, "Dehydration policy…": 4,
    "Refresh": 5, "View details": 6,
}


class PickerScreenHydrationMixin:
    """Wire dehydration capability probing, submenu verbs and execution into PickerScreen."""

    def _hydration_cap_key(self, rec: dict[str, Any]) -> tuple[Any, ...]:
        return (
            rec.get("source_kind", "machine-ssh"),
            rec.get("source_id"),
            rec.get("machine"),
            rec.get("env"),
        )

    def _hydration_caps_for(self, rec: dict[str, Any]) -> dict[str, Any] | None:
        now = time.monotonic()
        direct = rec.get("_hydration_capabilities")
        if isinstance(direct, dict) and direct.get("probed"):
            observed = direct.get("_observed_at")
            if observed is None or (isinstance(observed, (int, float)) and (now - float(observed)) < hydration_controls._CAP_TTL_SECS):
                return direct
            rec.pop("_hydration_capabilities", None)
        eng: Any = self
        store = getattr(eng, "_hydration_caps_by_source", None)
        key = self._hydration_cap_key(rec)
        if isinstance(store, dict):
            entry = store.get(key)
            if isinstance(entry, tuple) and len(entry) == 2:
                ts, saved = entry
                if isinstance(saved, dict) and saved.get("probed") and (now - float(ts)) < hydration_controls._CAP_TTL_SECS:
                    return saved
                store.pop(key, None)
        return hydration_controls.cached_capabilities(
            is_local=SubMenuScreen.record_is_local(rec, eng),
            machine=rec.get("machine"),
            env=rec.get("env"),
            source_id=rec.get("source_id"),
        )

    def _store_hydration_caps(self, rec: dict[str, Any], caps: dict[str, Any]) -> None:
        if not caps.get("probed"):
            return
        eng: Any = self
        store = getattr(eng, "_hydration_caps_by_source", None)
        if not isinstance(store, dict):
            store = {}
            eng._hydration_caps_by_source = store
        now = time.monotonic()
        stamped = {**caps, "_observed_at": now}
        store[self._hydration_cap_key(rec)] = (now, stamped)
        rec["_hydration_capabilities"] = dict(stamped)

    def _schedule_hydration_caps_probe(self, rec: dict[str, Any], *, menu: Any = None) -> None:
        """Start one deduplicated off-thread capability probe for ``rec``'s source."""
        eng: Any = self
        if not getattr(eng, "real_ops", False):
            return
        if rec.get("source_kind", "machine-ssh") != "machine-ssh":
            return
        if not hasattr(eng, "_run_bg"):
            return
        try:
            project = _context.project()
        except RuntimeError:
            return
        key = self._hydration_cap_key(rec)
        inflight: set[tuple[Any, ...]] | None = getattr(eng, "_hydration_caps_inflight", None)
        if not isinstance(inflight, set):
            inflight = set()
            eng._hydration_caps_inflight = inflight
        if key in inflight:
            return
        inflight.add(key)
        source = getattr(eng, "src", None)
        setup_epoch = getattr(eng, "_setup_epoch", None)

        def _probe() -> dict[str, Any]:
            return hydration_controls.probe_for_submenu(rec, eng, project)

        def _done(caps: dict[str, Any] | None) -> None:
            inflight.discard(key)
            if (
                caps is None
                or not caps.get("probed")
                or getattr(eng, "src", None) is not source
                or getattr(eng, "_setup_epoch", None) != setup_epoch
            ):
                return
            self._store_hydration_caps(rec, caps)
            # Refresh whichever matching-source SubMenuScreen is currently open,
            # including one opened/reopened while this deduplicated probe was running.
            open_screen = getattr(getattr(eng, "app", None), "screen", None)
            if isinstance(open_screen, SubMenuScreen):
                open_rec = getattr(open_screen, "_rec", None)
                if isinstance(open_rec, dict) and self._hydration_cap_key(open_rec) == key:
                    open_rec["_hydration_capabilities"] = dict(self._hydration_caps_for(open_rec) or caps)
                    eng._refresh_wt_submenu(open_rec, screen=open_screen)

        eng._run_bg("Hydration capabilities", _probe, _done, quiet=True)

    def _open_submenu(self) -> None:
        super()._open_submenu()  # type: ignore[misc]
        eng: Any = self
        menu = getattr(getattr(eng, "app", None), "screen", None)
        if not isinstance(menu, SubMenuScreen):
            return
        rec = getattr(menu, "_rec", None)
        if isinstance(rec, dict):
            self._schedule_hydration_caps_probe(rec, menu=menu)

    def _wt_submenu_verbs(self, rec: dict[str, Any]) -> tuple[list[str], dict[str, Any]]:
        acts, ext = super()._wt_submenu_verbs(rec)  # type: ignore[misc]
        extra = hydration_controls.hydration_menu_verbs(rec, self._hydration_caps_for(rec))
        if not extra:
            return acts, ext
        merged = list(acts)
        for verb in extra:
            if verb not in merged:
                merged.append(verb)
        return sorted(merged, key=lambda action: _SUBMENU_GROUPS.get(action, 3)), ext

    def _resume_decision(
        self,
        rec: dict[str, Any],
        no_mux: bool = False,
        ahp: bool = False,
        seed_prompt: str = "",
    ) -> dict[str, Any]:
        decision: dict[str, Any] = super()._resume_decision(  # type: ignore[misc]
            rec, no_mux=no_mux, ahp=ahp, seed_prompt=seed_prompt,
        )
        refused = hydration_controls.check_dehydrated_entry(self, rec, "Resume")
        if refused and not decision.get("deferred"):
            if self._hydration_caps_for(rec) is None:
                self._schedule_hydration_caps_probe(rec)
            return {
                **decision,
                "deferred": True,
                "reason": refused,
                "refusal_code": "hydration-unsupported",
            }
        return decision

    def _decide(self, decision: dict[str, Any], *, surface: str = "picker-action") -> bool:
        eng: Any = self
        if (
            isinstance(decision, dict)
            and not decision.get("deferred")
            and decision.get("action") in ("resume", "open", "restore")
        ):
            wt_id = decision.get("worktree_id")
            if isinstance(wt_id, str) and wt_id:
                match = next(
                    (
                        row for row in (getattr(eng, "data", None) or ())
                        if isinstance(row, dict)
                        and ((row.get("raw") or {}).get("id") == wt_id or row.get("id") == wt_id)
                        and row.get("machine") == decision.get("machine")
                        and row.get("env") == decision.get("env")
                    ),
                    None,
                )
                if match is not None:
                    refused = hydration_controls.check_dehydrated_entry(self, match, "Resume")
                    if refused:
                        if self._hydration_caps_for(match) is None:
                            self._schedule_hydration_caps_probe(match)
                        eng.debug = refused
                        eng.refresh()
                        return False
        return bool(super()._decide(decision, surface=surface))  # type: ignore[misc]

    def _wt_submenu_dispatch(
        self,
        rec: dict[str, Any],
        result: Any,
        *,
        ext: dict[str, Any] | None = None,
        workers: dict[str, Any] | None = None,
    ) -> None:
        if result is not None:
            cur = result[0]
            eng: Any = self
            refused = hydration_controls.check_dehydrated_entry(eng, rec, cur)
            if refused:
                eng.debug = refused
                return
            if hydration_controls.dispatch_hydration_verb(eng, rec, cur):
                return
        super()._wt_submenu_dispatch(rec, result, ext=ext, workers=workers)  # type: ignore[misc]

    def _run_hydration_progress(
        self, verb: str, op: str, rec: dict[str, Any], *, armed: bool, reason: str | None = None,
    ) -> None:
        eng: Any = self
        if picker_review.refuse(eng):
            return
        items = [{
            "key": eng._row_key(rec),
            "id4": rec.get("id4"),
            "title": rec.get("title", ""),
            "machine_env": rec.get("machine_env", ""),
            "state": "pending",
        }]
        eng.progress = {
            "verb": verb, "op": op, "scope": rec.get("id4", ""),
            "items": items, "recs": [rec], "picked": [],
            "ticks": 0, "steps": 3, "done": False, "armed": armed,
            "include_unused": False, "include_conversations": False,
            "reason": reason,
        }
        if armed:
            eng._start_progress()
        eng._open_progress()

    def _start_dehydrate(self, rec: dict[str, Any]) -> None:
        self._run_hydration_progress("Dehydrate", "dehydrate", rec, armed=False)

    def _start_rehydrate(self, rec: dict[str, Any]) -> None:
        self._run_hydration_progress("Rehydrate", "rehydrate", rec, armed=True)

    def _start_reconcile_hydration(self, rec: dict[str, Any]) -> None:
        self._run_hydration_progress("Reconcile hydration", "reconcile_hydration", rec, armed=True)

    def _start_hold_dehydration(self, rec: dict[str, Any]) -> None:
        eng: Any = self
        if picker_review.refuse(eng):
            return

        def _after(reason: str | None) -> None:
            if reason:
                self._run_hydration_progress(
                    "Hold dehydration", "hold_dehydration", rec, armed=True, reason=reason,
                )

        eng.app.push_screen(hydration_controls.HoldReasonScreen(rec), _after)

    def _start_clear_dehydration_hold(self, rec: dict[str, Any]) -> None:
        self._run_hydration_progress("Clear dehydration hold", "clear_dehydration_hold", rec, armed=True)

    def _start_dehydration_policy(self, rec: dict[str, Any]) -> None:
        eng: Any = self
        if picker_review.refuse(eng):
            return
        is_local = SubMenuScreen.record_is_local(rec, eng)
        target_label = str(rec.get("machine_env") or rec.get("machine") or "local")
        project = _context.project()

        def _load() -> dict[str, Any]:
            return hydration_controls.run_hydration_op(
                "hydration_policy", None, project=project, is_local=is_local,
                machine=rec.get("machine"), env=rec.get("env"), source_id=rec.get("source_id"),
            )

        def _loaded(policy: dict[str, Any] | None) -> None:
            def _picked(mode: str | None) -> None:
                if mode not in ("manual", "automatic"):
                    return

                def _save() -> dict[str, Any]:
                    return hydration_controls.run_hydration_op(
                        "set_hydration_mode", None, project=project, is_local=is_local,
                        machine=rec.get("machine"), env=rec.get("env"), source_id=rec.get("source_id"),
                        mode=mode,
                    )

                def _saved(res: dict[str, Any] | None) -> None:
                    eng.debug = hydration_controls.format_policy_notice(res or {}, target_label)
                    eng.refresh()

                eng._run_bg("Dehydration policy", _save, _saved, quiet=True)

            eng.app.push_screen(hydration_controls.DehydrationPolicyScreen(target_label, policy), _picked)

        eng._run_bg("Dehydration policy", _load, _loaded, quiet=True)

    def _start_progress(self) -> None:
        eng: Any = self
        p = getattr(eng, "progress", None)
        if not isinstance(p, dict) or p.get("op") not in hydration_controls.HYDRATION_OPS:
            super()._start_progress()  # type: ignore[misc]
            return
        if picker_review.refuse(eng) or not getattr(eng, "real_ops", False):
            return
        from . import maintenance

        tasks = maintenance.build_tasks(
            p["op"], p["recs"], eng.src,
            local=eng._src_local(),
            reason=p.get("reason"),
        )
        executor = maintenance.MaintenanceExecutor(p["op"], tasks)
        eng.executor = executor
        executor.start()

    def _poll_executor(self) -> None:
        super()._poll_executor()  # type: ignore[misc]
        eng: Any = self
        p = getattr(eng, "progress", None)
        ex = getattr(eng, "executor", None)
        if isinstance(p, dict) and ex is not None and p.get("op") in hydration_controls.HYDRATION_OPS:
            for it in p["items"]:
                key = it.get("key", it["id4"])
                it["result"] = ex.result(key)

    def _key_progress(self, key: str) -> None:
        eng: Any = self
        p = getattr(eng, "progress", None)
        if (
            isinstance(p, dict)
            and p.get("op") in hydration_controls.HYDRATION_OPS
            and p.get("armed", True)
            and not p.get("done")
            and getattr(eng, "executor", None) is not None
            and key in ("escape", "q")
        ):
            verb = str(p.get("verb") or "Hydration")
            eng.debug = f"{verb} is still running; wait for it to settle rather than cancelling mid-operation."
            return
        super()._key_progress(key)  # type: ignore[misc]
