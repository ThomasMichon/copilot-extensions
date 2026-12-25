"""PickerScreen mixin dispatching confirmed Universal Prompt Omnibox outcomes.

Kept in a dedicated strictly-typed module so Picker Omnibox workflow dispatch
satisfies whole-file strict typechecking without pulling legacy untyped mixins
into the strict ratchet.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from ... import harness_state, picker_review
from .omnibox_client import (
    OmniboxResult,
    _select_new_footprint_root,
    degraded_verdict,
    queue_dispatch_task,
)
from .omnibox_screen import OmniboxScreen

QueueFn = Callable[..., dict[str, Any]]


def canonicalize_remote(url: str | None) -> str | None:
    """Reduce a git remote URL or slug to Dispatch's canonical repository lane.

    Mirrors ``agent_dispatch.identity.canonicalize_remote`` so tasks queued from
    Worktree Manager land on the exact device-independent lane key (for example
    ``github.com/owner/repo`` or ``gitea.example.com/owner/repo``) that Dispatch
    workers filter on.
    """
    if not url:
        return None
    s = url.strip()
    if not s:
        return None
    if "://" in s:
        s = s.split("://", 1)[1]
        if "@" in s.split("/", 1)[0]:
            s = s.split("@", 1)[1]
        host, _, path = s.partition("/")
    elif "@" in s and ":" in s.split("@", 1)[1]:
        s = s.split("@", 1)[1]
        host, _, path = s.partition(":")
    else:
        host, _, path = s.partition("/")
    host = host.split(":", 1)[0].lower()
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    canonical = f"{host}/{path}".strip("/")
    return canonical or None


def _registry_dirs(home_dir: Path | None = None) -> tuple[Path, ...]:
    home = home_dir if home_dir is not None else Path.home()
    selected = _select_new_footprint_root(home, "registry")
    legacy = home / ".agent-worktrees"  # marketplace-isolation: allow registry
    if selected is not None:
        return (selected, legacy)
    return (legacy,)


def _git_origin_url(repo_dir: Path) -> str | None:
    exe = shutil.which("git")
    if exe is None or not repo_dir.is_dir():
        return None
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed argv, exe via shutil.which
            [exe, "-C", str(repo_dir), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def resolve_project_repo_lane(
    project_name: str,
    *,
    home_dir: Path | None = None,
    fallback_dirs: tuple[str, ...] = (),
) -> str:
    """Resolve a registered Picker project name to Dispatch's canonical repo lane.

    Must be called off the UI thread (reads ``projects.yaml``, ``repos.yaml``,
    per-project ``config.yaml``, and optionally ``git remote get-url origin``).
    """
    proj = project_name.strip()
    if not proj:
        return ""
    if "://" in proj or "@" in proj or "/" in proj:
        return canonicalize_remote(proj) or ""

    home = home_dir if home_dir is not None else Path.home()
    candidate_names: list[str] = [proj]
    anchor_paths: list[str] = [p for p in fallback_dirs if p and p.strip()]
    pkey = harness_state._platform_key()

    for reg_dir in _registry_dirs(home):
        projects_doc = harness_state._read_yaml(reg_dir / "projects.yaml")
        repos_doc = harness_state._read_yaml(reg_dir / "repos.yaml")
        projects_map = projects_doc.get("projects")
        repos_map = repos_doc.get("repos")
        proj_entry = projects_map.get(proj) if isinstance(projects_map, dict) else None
        if isinstance(proj_entry, dict):
            for key in ("repo", "repo_name"):
                val = proj_entry.get(key)
                if isinstance(val, str) and val.strip() and val.strip() not in candidate_names:
                    candidate_names.append(val.strip())
            anchor = proj_entry.get("anchor")
            if isinstance(anchor, str) and anchor.strip():
                anchor_paths.append(anchor.strip())
            cfg_dir = proj_entry.get("config_dir")
            if isinstance(cfg_dir, str) and cfg_dir.strip():
                cfg_doc = harness_state._read_yaml(Path(cfg_dir).expanduser() / "config.yaml")
                rname = cfg_doc.get("repo_name")
                if isinstance(rname, str) and rname.strip() and rname.strip() not in candidate_names:
                    candidate_names.append(rname.strip())

        if isinstance(repos_map, dict):
            for name in candidate_names:
                repo_entry = repos_map.get(name)
                if not isinstance(repo_entry, dict):
                    continue
                remote = repo_entry.get("remote")
                if isinstance(remote, str) and remote.strip():
                    canon = canonicalize_remote(remote)
                    if canon:
                        return canon
                rpath = harness_state._registered_repo_path(repo_entry, pkey)
                if rpath:
                    anchor_paths.append(rpath)

    cfg_doc = harness_state.project_config(proj, home_dir=home)
    if isinstance(cfg_doc, dict):
        rname = cfg_doc.get("repo_name")
        if isinstance(rname, str) and rname.strip() and rname.strip() != proj:
            for reg_dir in _registry_dirs(home):
                repos_map = harness_state._read_yaml(reg_dir / "repos.yaml").get("repos")
                if isinstance(repos_map, dict):
                    repo_entry = repos_map.get(rname.strip())
                    if isinstance(repo_entry, dict):
                        remote = repo_entry.get("remote")
                        if isinstance(remote, str) and remote.strip():
                            canon = canonicalize_remote(remote)
                            if canon:
                                return canon
                        rpath = harness_state._registered_repo_path(repo_entry, pkey)
                        if rpath:
                            anchor_paths.append(rpath)

    seen_dirs: set[str] = set()
    for raw_dir in anchor_paths:
        if raw_dir in seen_dirs:
            continue
        seen_dirs.add(raw_dir)
        origin = _git_origin_url(Path(raw_dir).expanduser())
        if origin:
            canon = canonicalize_remote(origin)
            if canon:
                return canon

    return ""


def admit_worktree_resume(rec: dict[str, Any]) -> str | None:
    """Apply admission gates for seeded cold-session Resume delivery.

    Seeded Resume only supports cold ``machine-ssh`` worktrees (never
    provider-backed read-only rows, sessionless managed children, or already
    live ``mux_live`` sessions).
    """
    if rec.get("source_kind") != "machine-ssh":
        return "provider-backed worktrees are read-only"
    if rec.get("managed_child") and not rec.get("mux_live"):
        return "workspace has no session here; navigate to its controller or Refresh"
    if rec.get("mux_live"):
        return "target worktree already has a live session; open it directly instead of cold Resume"
    return None


def _resolve_explicit_steward(picker: Any) -> tuple[dict[str, Any] | None, str]:
    """Resolve a designated steward worktree by explicit ID or charter/role metadata."""
    rows = [r for r in (getattr(picker, "data", ()) or ()) if isinstance(r, dict)]
    explicit_id = (
        getattr(picker, "_omnibox_steward_worktree_id", None)
        or os.environ.get("WORKTREE_MANAGER_STEWARD_WORKTREE_ID")
    )
    if isinstance(explicit_id, str) and explicit_id.strip():
        target = explicit_id.strip()
        matches = [r for r in rows if str((r.get("raw") or {}).get("id") or "") == target]
        if len(matches) == 1:
            return matches[0], ""
        return None, f"designated steward worktree {target!r} is not loaded"

    role_matches = []
    for row in rows:
        raw_obj = row.get("raw")
        raw: dict[str, Any] = raw_obj if isinstance(raw_obj, dict) else {}
        role = str(row.get("role") or raw.get("role") or "").strip().lower()
        charter_obj = row.get("charter") if row.get("charter") is not None else raw.get("charter")
        is_steward_charter = False
        if isinstance(charter_obj, dict):
            ck = str(charter_obj.get("charter_kind") or "").strip().lower()
            eff = str(charter_obj.get("effort_ref") or "").strip().lower()
            crole = str(charter_obj.get("role") or "").strip().lower()
            if crole == "steward" or (ck == "standing" and eff in ("fleet-steward", "steward")):
                is_steward_charter = True
        elif isinstance(charter_obj, str):
            if charter_obj.strip().lower() in ("fleet-steward", "steward"):
                is_steward_charter = True
        if role == "steward" or is_steward_charter:
            role_matches.append(row)
    if len(role_matches) == 1:
        return role_matches[0], ""
    if len(role_matches) > 1:
        return None, "multiple steward worktrees are loaded; select one explicitly"
    return None, "no steward worktree with explicit role/identity is loaded"


class PickerScreenOmniboxMixin:
    """Mixin wiring ``Ctrl+P`` Omnibox modal + 4-outcome Picker dispatch."""

    def _omnibox_worktree_choices(self) -> list[tuple[str, str]]:
        choices: list[tuple[str, str]] = []
        seen: set[str] = set()
        for row in getattr(self, "data", ()) or ():
            raw = row.get("raw") if isinstance(row, dict) else None
            wid = str((raw or {}).get("id") or "").strip()
            if not wid or wid in seen:
                continue
            seen.add(wid)
            title = str(row.get("title") or wid)
            choices.append((wid, title))
        return choices

    def _omnibox_project_scope(self) -> tuple[str | None, str, tuple[str, ...]]:
        """Read explicit repo override or bound Picker project metadata without I/O."""
        override = getattr(self, "_omnibox_repo", None)
        if isinstance(override, str) and override.strip():
            return override.strip(), "", ()
        try:
            from .. import context

            proj = str(context.project() or "").strip()
            boot = context.project_bootstrap()
            dirs: list[str] = []
            if boot is not None:
                for candidate in (boot.cwd, boot.workspace):
                    if isinstance(candidate, str) and candidate.strip():
                        dirs.append(candidate.strip())
            return None, proj, tuple(dirs)
        except Exception:
            return None, "", ()

    def _handle_omnibox_result(
        self,
        result: OmniboxResult | None,
        *,
        queue_fn: QueueFn | None = None,
    ) -> None:
        if result is None:
            return
        picker: Any = self
        outcome = result.outcome
        prompt = result.prompt
        # Retain confirmed prompt up front with a monotonic draft generation so
        # refused routes, async launch-intent persistence failures, and stale
        # background Queue callbacks never clobber a newer draft.
        draft_gen = int(getattr(picker, "_omnibox_draft_gen", 0)) + 1
        picker._omnibox_draft_gen = draft_gen
        picker._omnibox_last_prompt = prompt

        if outcome == "create-worktree":
            tm, te = picker.create_target()
            decision: dict[str, Any] = {
                "action": "new",
                "machine": tm,
                "env": te,
                "is_local": None,
                "options": {"seed_prompt": prompt},
            }
            try:
                decision["is_local"] = picker.src.is_local(tm, te)
            except RuntimeError as exc:
                decision.update(deferred=True, reason=str(exc))
            picker._decide(decision, surface="omnibox")
            return

        if outcome == "route-existing":
            wid = result.target_worktree_id
            rec, err = picker._find_internal_worktree(wid)
            if rec is None:
                picker.notify(
                    f"Omnibox route failed ({wid or 'no target'}): {err}",
                    severity="error",
                )
                return
            refusal = admit_worktree_resume(rec)
            if refusal is not None:
                picker.notify(f"Omnibox route refused: {refusal}", severity="error")
                return
            resume_decision = picker._resume_decision(rec, seed_prompt=prompt)
            picker._decide(resume_decision, surface="omnibox")
            return

        if outcome == "queue-task":
            if picker_review.refuse(picker):
                picker.notify(picker_review.MESSAGE, severity="warning")
                return
            is_mock = bool(getattr(picker, "mock_mode", False)) or not bool(
                getattr(picker, "real_ops", True)
            )
            if queue_fn is None and is_mock:
                picker._omnibox_last_prompt = ""
                picker.notify(f"Simulated queue task (mock mode): {prompt[:60]}")
                return
            explicit_repo, project_name, fallback_dirs = self._omnibox_project_scope()
            scope_key = explicit_repo or project_name
            if not scope_key:
                picker.notify(
                    "Queue task refused: no bound project repository lane.",
                    severity="error",
                )
                return
            pending_dedup: dict[tuple[str, str], str] = getattr(
                picker, "_omnibox_pending_dedup", {}
            )
            picker._omnibox_pending_dedup = pending_dedup
            inflight_slots: dict[tuple[str, str], dict[str, Any]] = getattr(
                picker, "_omnibox_inflight_slots", {}
            )
            picker._omnibox_inflight_slots = inflight_slots
            dedup_slot = (scope_key, prompt)
            existing_slot = inflight_slots.get(dedup_slot)
            if existing_slot is not None:
                existing_slot["draft_gen"] = draft_gen
                picker.notify("Queue task already in flight for this prompt.")
                return
            dedup_key = pending_dedup.get(dedup_slot)
            if not dedup_key:
                dedup_key = f"wm-omnibox-{uuid.uuid4().hex[:16]}"
                pending_dedup[dedup_slot] = dedup_key
            slot_state: dict[str, Any] = {
                "submission_id": f"{dedup_key}:{draft_gen}",
                "draft_gen": draft_gen,
            }
            inflight_slots[dedup_slot] = slot_state

            fn = queue_fn or queue_dispatch_task

            def _work() -> tuple[dict[str, Any] | None, str | None]:
                try:
                    if explicit_repo:
                        repo = canonicalize_remote(explicit_repo) or explicit_repo
                    else:
                        extra_dirs = list(fallback_dirs)
                        try:
                            from .. import project_config

                            repo_dir = project_config._repo_dir(project_name).strip()
                            if repo_dir:
                                extra_dirs.append(repo_dir)
                        except Exception:
                            pass
                        repo = resolve_project_repo_lane(
                            project_name,
                            fallback_dirs=tuple(extra_dirs),
                        )
                        if not repo:
                            return (
                                None,
                                f"cannot resolve canonical repository lane for project {project_name!r}",
                            )
                    created = fn(prompt, repo=repo, dedup_key=dedup_key)
                    return created, None
                except Exception as exc:
                    return None, str(exc) or type(exc).__name__

            def _done(outcome_pair: Any) -> None:
                if inflight_slots.get(dedup_slot) is slot_state:
                    inflight_slots.pop(dedup_slot, None)
                if not isinstance(outcome_pair, tuple) or len(outcome_pair) != 2:
                    picker.notify("Queue task failed: unexpected worker result", severity="error")
                    return
                created, err_msg = outcome_pair
                is_current_draft = getattr(picker, "_omnibox_draft_gen", 0) == slot_state["draft_gen"]
                if err_msg is not None:
                    if is_current_draft:
                        picker._omnibox_last_prompt = prompt
                    picker.notify(
                        f"Queue task failed (retry will reuse dedup key): {err_msg}",
                        severity="error",
                    )
                    return
                if pending_dedup.get(dedup_slot) == dedup_key:
                    pending_dedup.pop(dedup_slot, None)
                if is_current_draft:
                    picker._omnibox_last_prompt = ""
                tid = created.get("id") if isinstance(created, dict) else ""
                picker.notify(f"Queued dispatch task {tid or 'ok'}: {prompt[:60]}")

            try:
                picker._run_bg("Queue dispatch task", _work, _done, quiet=True)
            except Exception:
                if inflight_slots.get(dedup_slot) is slot_state:
                    inflight_slots.pop(dedup_slot, None)
                raise
            return

        # Outcome 3: steward-answer — resolve only by explicit identity/role
        # (never title substring); retain prompt cleanly when unavailable.
        steward_rec, steward_err = _resolve_explicit_steward(picker)
        if steward_rec is not None:
            refusal = admit_worktree_resume(steward_rec)
            if refusal is not None:
                picker.notify(f"Steward route refused: {refusal}", severity="error")
                return
            steward_decision = picker._resume_decision(steward_rec, seed_prompt=prompt)
            picker._decide(steward_decision, surface="omnibox")
            return

        picker.notify(
            f"Steward unavailable ({steward_err}) — prompt retained; press Ctrl+P to adjust.",
            severity="warning",
        )

    def action_open_omnibox(self) -> None:
        picker: Any = self
        if isinstance(picker.app.screen, OmniboxScreen):
            return
        route_fn = getattr(picker, "_omnibox_route_fn", None)
        if route_fn is None:
            if picker_review.active():
                route_fn = lambda _p: degraded_verdict("read_only_review_mode")  # noqa: E731
            elif bool(getattr(picker, "mock_mode", False)) or not bool(
                getattr(picker, "real_ops", True)
            ):
                route_fn = lambda _p: degraded_verdict("mock_mode_simulated")  # noqa: E731
        queue_fn = getattr(picker, "_omnibox_queue_fn", None)
        last_prompt = str(getattr(picker, "_omnibox_last_prompt", "") or "")
        picker.app.push_screen(
            OmniboxScreen(
                route_fn=route_fn,
                initial_prompt=last_prompt,
                worktrees=self._omnibox_worktree_choices(),
            ),
            lambda res: self._handle_omnibox_result(res, queue_fn=queue_fn),
        )
