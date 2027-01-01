"""CLI entry point -- subcommand dispatcher for agent-worktrees.

Usage (via binstub):
    <project>                             # launch interactive picker
    <project> --no-update                 # skip pre-flight auto-update
    <project> --no-mux                    # bypass tmux/psmux multiplexer
    <project> resolve [--dry-run]         # emit JSON launch plan
    <project> get <key>                   # query project paths

Usage (direct):
    agent-worktrees resolve [--dry-run] [--recovery] [--no-mux] [-- args...]
    agent-worktrees resolve --json --worktree-id <id>
    agent-worktrees list [--json] [--tracking-status active|complete|...]
    agent-worktrees create [--json]       # programmatic: make a worktree, no launch
    agent-worktrees embody [--worktree-id <id> | --new] [--seed S]  # spawn mux+Copilot
    agent-worktrees finalize [worktree-id | --worktree-id ID] [--dry-run] [--json]
    agent-worktrees mark-complete [worktree-id] [--title T] [--title-only]
    agent-worktrees status [--json]
    agent-worktrees cleanup [--clean] [--include-unused] [--max-age-days N]
    agent-worktrees validate [--dry-run] [--files F...]
    agent-worktrees install [--force] [--machine NAME]
    agent-worktrees uninstall [--remove-config]
    agent-worktrees update
    agent-worktrees install-status
    agent-worktrees get <key>
    agent-worktrees services list [--json]
    agent-worktrees services status [--json]
    agent-worktrees services check-stale <install_dir> <repo_dir>
    agent-worktrees repos list [--type project|repo] [--json]
    agent-worktrees repos find <name>
    agent-worktrees repos srcroot [--set PATH] [--platform P]
    agent-worktrees config-root [--destination PATH] [--json]
    agent-worktrees knowledge compose-plugins [--json] [--cwd PATH]
    agent-worktrees pre-launch
    agent-worktrees reconcile-plugins [--machine M]

JSON mode (--json):
    stdout is machine-parseable JSON only, stderr is log output only.
    No TTY prompts, no picker, no color.  Stable schema with version field.
    Non-zero exit codes for errors with JSON error envelope on stdout.
    --json implies --no-mux.

When invoked with no subcommand (or unrecognized flags), the default
behaviour is "launch": exec into launch-session.sh with passthrough args.
The ``agent-worktrees`` prefix is stripped for SSH compatibility
(``<project> agent-worktrees cleanup`` still works).
"""

from __future__ import annotations

import sys as sys

if __name__ == "__main__":
    import os as _os
    if _os.environ.get("CE_TERMINAL_CAPABILITY_QUERY") == "1" or _os.environ.get("CE_TERMINAL_LAUNCH"):
        from . import terminal_launch as _terminal_launch
        _terminal_launch.exit_for_query()
        _terminal_launch.validate_or_exit()
    from .current_roster_entry import run_module_if_selected
    run_module_if_selected()
    if len(sys.argv) == 3 and sys.argv[1] == "--project":
        from .picker_fast_entry import dispatch as _dispatch_resident_picker

        _resident_picker_result = _dispatch_resident_picker(sys.argv[1:])
        if _resident_picker_result is not None:
            raise SystemExit(_resident_picker_result)

from . import _main_lazy_exports, output, pr_author_commands

import argparse
import json
import os as os
import threading as threading
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, ParamSpec, Protocol, TypeVar, TypedDict, cast

# `-m agent_worktrees` executes this file as "__main__". Alias it before
# pr_cli imports the qualified module as core, otherwise a second execution
# encounters the partially initialized pr_cli module and fails (#2650).
sys.modules.setdefault(f"{__package__}.__main__", sys.modules[__name__])
from lazy_cli_dispatch import self_override as _shared_self_override


def _need(*names: str) -> None:
    """Resolve one or more lazy exports into this module's namespace on demand."""
    ns = globals()
    pkg = __package__ or "agent_worktrees"
    for name in names:
        if name not in ns:
            _main_lazy_exports.resolve(name, ns, pkg)


if TYPE_CHECKING:
    import contextlib as contextlib, dataclasses as dataclasses, hashlib as hashlib, platform as platform, secrets as secrets, shutil as shutil, signal as signal, socket as _socket, subprocess as subprocess
    from agent_procutil import detached_kwargs as detached_kwargs, no_window_kwargs as no_window_kwargs, windowless_daemon_kwargs as _windowless_daemon_kwargs_impl, windowless_python_env as windowless_python_env
    from .resident_recovery import dispatch_lazy as _shared_dispatch_lazy
    from . import (
        activity as activity, charter_metadata as charter_metadata, checkout_hydration_catalog as hydration_catalog, claim_kinds_registry as claim_kinds_registry, claimant as claimant_mod, claims_rank as claims_rank,
        codename_tracking as codename_tracking, config as cfg, disposition_history as disposition_history, effort_focus as effort_focus, finalize as fin, front_door_cli as front_door_cli, git_ops as git_ops,
        handoff_trace as handoff_trace, installer as inst, launch_registry as launch_registry, list_cache as list_cache, locks as locks, loop_governance as loop_governance_mod, pane_lifecycle as pane_lifecycle,
        permissions as permissions, pr_config as pr_config, pr_ops as pr_ops, procs as procs, profile_assignment as profile_assignment, prune as prune, reciprocal_presentation as reciprocal_presentation,
        reclaim as reclaim, services as _svc, sessions as sessions, sessions_pane_retire as sessions_pane_retire, startup_policy as startup_policy,
        terminal_identity as terminal_identity, terminal_launch as _terminal_launch, tracking as tracking, tracking_lifecycle as tracking_lifecycle, worktree_identity as worktree_identity,
        worktree_status_audit as worktree_status_audit,
    )
    from .copilot_launch_prefs import normalize_bash_forwarding as _normalize_bash_forwarding, resolve_launch_pref_flags as resolve_launch_pref_flags
    from .front_door_cli import (
        _CONTROL_PLANE_PROVIDER_ENV as _CONTROL_PLANE_PROVIDER_ENV, _CONTROL_PLANE_PROVIDERS_DIR_ENV as _CONTROL_PLANE_PROVIDERS_DIR_ENV, _CORE_SLUGS as _CORE_SLUGS, _NO_PROJECT_COMMANDS as _NO_PROJECT_COMMANDS,
        _PROJECT_ARG_SLUGS as _PROJECT_ARG_SLUGS, _PROJECT_CHDIR_VERBS as _PROJECT_CHDIR_VERBS, _WORKTREE_MANAGER_ENGINE_ARGV_ENV as _WORKTREE_MANAGER_ENGINE_ARGV_ENV, _WORKTREE_MANAGER_INSTALL_PS1 as _WORKTREE_MANAGER_INSTALL_PS1,
        _WORKTREE_MANAGER_INSTALL_SH as _WORKTREE_MANAGER_INSTALL_SH, _WORKTREE_MANAGER_REPO_URL as _WORKTREE_MANAGER_REPO_URL, _agent_worktrees_launch_command as _agent_worktrees_launch_command, _anchor_for_project as _anchor_for_project,
        _bundled_picker_available as _bundled_picker_available, _caller_project_worktree as _caller_project_worktree, _canonical_slug as _canonical_slug, _chdir_verb_for as _chdir_verb_for, _current_version_slot as _current_version_slot,
        _cwd_is_inside_project as _cwd_is_inside_project, _exec_worktree_manager as _exec_worktree_manager, _extract_project_flag as _extract_project_flag, _git_toplevel as _git_toplevel, _guard_project_scope as _guard_project_scope,
        _installed_sibling_slugs as _installed_sibling_slugs, _is_headless_project as _is_headless_project, _is_no_project_invocation as _is_no_project_invocation, _is_noninteractive_invocation as _is_noninteractive_invocation,
        _is_registered_project as _is_registered_project, _launch_probe_env as _launch_probe_env, _probe_worktree_manager_version as _probe_worktree_manager_version, _resolve_active_project as _resolve_active_project,
        _resolve_direct_launch_plan as _resolve_direct_launch_plan, _resolve_project_checkout as _resolve_project_checkout, _reverse_lookup_project as _reverse_lookup_project, _route_to_sibling_plugin as _route_to_sibling_plugin,
        _run_direct_launch_fallback as _run_direct_launch_fallback, _run_post_exit_for_direct_launch as _run_post_exit_for_direct_launch, _safe_cwd as _safe_cwd, _sibling_binstub as _sibling_binstub,
        _usable_worktree_manager as _usable_worktree_manager, _usable_worktree_manager_launcher_dir as _usable_worktree_manager_launcher_dir, _wait_for_launch_child as _wait_for_launch_child, _worktree_manager_health as _worktree_manager_health,
        _worktree_manager_path as _worktree_manager_path, _worktree_manager_root as _worktree_manager_root, _worktrees_verbs as _worktrees_verbs, cmd_headless_bare as cmd_headless_bare, cmd_help_unrouted as cmd_help_unrouted,
        cmd_manager_install_trigger as cmd_manager_install_trigger, cmd_noninteractive_bare as cmd_noninteractive_bare, dispatch_bare_invocation as dispatch_bare_invocation,
    )
    from .handoff_cutover import (
        _STAGE13_CLAIM_RETRIES as _STAGE13_CLAIM_RETRIES, _STAGE13_CLAIM_RETRY_DELAY_S as _STAGE13_CLAIM_RETRY_DELAY_S, _conclude_retired_predecessor as _conclude_retired_predecessor, _dispatch_handoff_repair as _dispatch_handoff_repair,
        _handoff_cutover_retire_result as _handoff_cutover_retire_result, _handoff_cutover_retry_result as _handoff_cutover_retry_result, _handoff_cutover_spawn_result as _handoff_cutover_spawn_result,
        _latest_handoff_cutover_retry_handoff as _latest_handoff_cutover_retry_handoff, _maybe_emit_stage_13 as _maybe_emit_stage_13, _resolve_handoff_cutover_target as _resolve_handoff_cutover_target,
        _resolve_retire_pane_mux_session as _resolve_retire_pane_mux_session, _settle_predecessor_session_claim as _settle_predecessor_session_claim, _wait_for_handoff_candidate as _wait_for_handoff_candidate,
    )
    from .launch_environment import _build_env as _build_env
    from .launch_preflight import LaunchPreflight as LaunchPreflight, LaunchPreflightError as LaunchPreflightError
    from .manager_launch_cli import cmd_launch as cmd_launch
    from .output import _emit_register_session_result as _emit_register_session_result
    apply_process_launcher: Callable[[list[str], argparse.Namespace, type[Exception]], list[str]] = cast(Any, None)
    quote_powershell_command: Callable[[list[str], type[Exception]], list[str]] = cast(Any, None)
    bind_execution_directory: _BindExecutionDirectory = cast(Any, None)
    native_option_tokens: _NativeOptionTokens = cast(Any, None)
    from .status_segment_cache import _StatusSegmentCache as _StatusSegmentCache
    from .tracking import _controller_findings as _controller_findings, _controller_metadata as _controller_metadata
    from .update_stage import cmd_stage_update as cmd_stage_update, discover_plugin_dir as _discover_plugin_dir
    from .worktree_creation import (
        _carve_paired_knowledge as _carve_paired_knowledge, _create_worktree_core as _create_worktree_core, _creation_parent_session as _creation_parent_session, _journal_owner_reciprocal_claim as _journal_owner_reciprocal_claim,
        _paired_knowledge_allocation_preflight as _paired_knowledge_allocation_preflight, _prepare_worktree_source as _prepare_worktree_source, _stamp_and_compose_paired_knowledge as _stamp_and_compose_paired_knowledge,
    )
    from .worktree_identity import (
        _adopt_linked_worktree as _adopt_linked_worktree, _infer_worktree_id_from_cwd as _infer_worktree_id_from_cwd, _infer_worktree_id_from_worktree_root as _infer_worktree_id_from_worktree_root,
        _worktree_id_from_git as _worktree_id_from_git, _worktree_path_for_id as _worktree_path_for_id, resolve_worktree_id_by_codename as resolve_worktree_id_by_codename,
    )
    from .worktree_status_audit import cmd_worktree_status_audit as cmd_worktree_status_audit
    from .worktree_status_compute import _worktree_status_fact as _worktree_status_fact
    from .pr_merge_cli import _pr_merge_usage as _pr_merge_usage
    from .pr_merge_cli import _pr_merge_print_human as _pr_merge_print_human
    from .pr_merge_cli import _pr_merge_now as _pr_merge_now
    from .pr_merge_cli import cmd_pr_merge_dispatch as cmd_pr_merge_dispatch
    from .context_get_keys import GET_KEYS as _GET_KEYS  # noqa: F401 -- lazy compatibility export
    from .session_title import capture_session_title as _capture_session_title  # noqa: F401 -- lazy compatibility export
    from .project_adoption import prepare_namespaced_project_state as _prepare_namespaced_project_state  # noqa: F401 -- lazy compatibility export
    from .context_cli import cmd_picker_paths as cmd_picker_paths
    from .picker_reconcile_cli import cmd_picker_reconcile_local as cmd_picker_reconcile_local
    from .update_stage import discover_plugin_dir as discover_plugin_dir
    from single_instance_lease import SingleInstance
    from .config_cache import ConfigCacheSession
    from .closure_descriptor import ClosureDescriptor
    from .downstream_obligations import DownstreamProjection, Observation
    from .prune import CleanupDisposition
    from .finalize_lock import FinalizeLock
    from .mux_link import ManagedMuxCache
    from .providers import PullResult
    from .pr_selected_publication import Publication
    from .worktrees_producer import ObservationOwner
    from . import (
        claims_cli, repository_setup, cleanup_gc_cli, context_cli, copilot_cli, copilot_identity_cli,
        finalize_cli, follow_ups_cli, git_cli, handoff_cancel_cli as handoff_cancel_cli,
        handoff_cli, handoff_diagnostics as handoff_diagnostics, handoff_successor_repair_cli as
        handoff_successor_repair_cli, installation_cli, list_cli, maintenance_cli, doctor_render as
        doctor_render, picker_profiles_cli, pr_cli as pr_cli, pr_state_cli, reap_cli, reclaim_cli,
        related_cli, resource_producer_cli, resolve_cli, resolve_launch_cli as resolve_launch_cli,
        resolve_machine_cli as resolve_machine_cli, resolve_picker_cli as resolve_picker_cli,
        resolve_system_cli as resolve_system_cli, repos_cli, identifier_blocklist_cli,
        session_binding_cli as session_binding_cli, session_inspection_cli as session_inspection_cli,
        services_cli, session_metadata_cli, session_tracking_cli as session_tracking_cli, status_bar_cli,
        status_cli, status_monitor_cli, historical_daemons_cli, status_monitor_reap_stale,
        status_monitor_runtime, status_updater_cli, update_cli, worktree_ops_cli, terminal_conclusion as
        terminal_conclusion,
    )
    from .pr_cli import (
        _infer_active_repo_slug as _infer_active_repo_slug, _infer_active_github_slug as
        _infer_active_github_slug, _pr_watch_usage as _pr_watch_usage, _pr_parse_repo as _pr_parse_repo,
        _tracked_pr_head_evidence as _tracked_pr_head_evidence, _tracked_pr_pushed_head as
        _tracked_pr_pushed_head, _classify_pr_operands as _classify_pr_operands,
        _pr_watch_review_blocking as _pr_watch_review_blocking, cmd_pr_watch_dispatch as
        cmd_pr_watch_dispatch, _PR_NAMESPACE as _PR_NAMESPACE, _pr_usage as _pr_usage,
        cmd_pr_research_dispatch as cmd_pr_research_dispatch, cmd_pr_dispatch as cmd_pr_dispatch,
    )
    from .context_cli import (
        _resolve_lease_origin as _resolve_lease_origin, _pr_reminder_for as _pr_reminder_for,
        _emit_pr_reminder as _emit_pr_reminder, cmd_deploy_instructions as cmd_deploy_instructions,
        cmd_machine_context as cmd_machine_context, cmd_get as cmd_get, cmd_picker_bootstrap as
        cmd_picker_bootstrap, cmd_repair_stale_anchor as cmd_repair_stale_anchor, cmd_install_status as
        cmd_install_status, cmd_installer_readiness as cmd_installer_readiness,
        cmd_reconcile_marketplaces as cmd_reconcile_marketplaces, cmd_state_root_dispatch as
        cmd_state_root_dispatch, cmd_coordination_readiness_dispatch as
        cmd_coordination_readiness_dispatch, cmd_config_root_dispatch as cmd_config_root_dispatch,
        cmd_knowledge_dispatch as cmd_knowledge_dispatch,
    )
    from .services_cli import (
        _resolve_environment as _resolve_environment, _WORKTREE_VERBS as _WORKTREE_VERBS,
        _is_copilot_plugin_name as _is_copilot_plugin_name, _plugin_managed_notice as _plugin_managed_notice,
        cmd_worktree_dispatch as cmd_worktree_dispatch, cmd_services_dispatch as cmd_services_dispatch,
    )
    _repo_for_record: Callable[[cfg.Config, tracking.WorktreeRecord], cfg.RepoConfig | None]
    from .repos_cli import (
        _clarify_registration_account as _clarify_registration_account, cmd_repos_dispatch as
        cmd_repos_dispatch, cmd_accounts_dispatch as cmd_accounts_dispatch,
    )
    from .copilot_identity_cli import cmd_copilot_identity_dispatch as cmd_copilot_identity_dispatch
    from .related_cli import (
        _related_usage as _related_usage, _related_opt as _related_opt, _related_anchor as _related_anchor,
        _related_current_machine as _related_current_machine, _related_config_source_anchors as
        _related_config_source_anchors, _related_lookup_anchors as _related_lookup_anchors, _related_doctor as
        _related_doctor, _render_related_findings as _render_related_findings, _related_conduct as
        _related_conduct, cmd_related_dispatch as cmd_related_dispatch,
    )
    from .session_tracking_cli import (
        _all_tracking_dirs as _all_tracking_dirs, _find_tracking_file as _find_tracking_file,
        _find_tracking_file_exact as _find_tracking_file_exact, _find_tracking_file_by_session as
        _find_tracking_file_by_session, _project_for_tracking_file as _project_for_tracking_file,
        _relocate_active_project_for_worktree as _relocate_active_project_for_worktree, cmd_list_sessions as
        cmd_list_sessions, cmd_head_session as cmd_head_session, cmd_worktree_lineage as cmd_worktree_lineage,
        cmd_worktree_status_bundle as cmd_worktree_status_bundle, cmd_conclude_session as
        cmd_conclude_session, cmd_conclude_disposable as cmd_conclude_disposable, cmd_link_succession as
        cmd_link_succession, cmd_session_transcript as cmd_session_transcript, cmd_session_tail as
        cmd_session_tail, cmd_recent_messages as cmd_recent_messages,
    )
    from .handoff_successor_repair_cli import cmd_resolve_handoff_successor as cmd_resolve_handoff_successor
    from .session_metadata_cli import (
        _resolve_worktree_for_read as _resolve_worktree_for_read, _session_role as _session_role,
        _CONCLUDED_STATES as _CONCLUDED_STATES, _pending_handoff_predecessor_safe as
        _pending_handoff_predecessor_safe, _succession_header as _succession_header, _effort_orientation as
        _effort_orientation, cmd_session_role as cmd_session_role, cmd_history_digest as cmd_history_digest,
        _effort_focus_output as _effort_focus_output, _effort_storage_root as _effort_storage_root,
        cmd_effort_focus as cmd_effort_focus, cmd_claimant_liveness as cmd_claimant_liveness,
        cmd_codename_lookup as cmd_codename_lookup, cmd_session_lock as cmd_session_lock,
    )
    from .session_binding_cli import (
        _activate_session_binding as _activate_session_binding, _bind_nudge_should_fire as
        _bind_nudge_should_fire, _bind_nudge_decision as _bind_nudge_decision, cmd_register_session as
        cmd_register_session, cmd_deregister_session as cmd_deregister_session, cmd_bind_session as
        cmd_bind_session, cmd_bind_nudge as cmd_bind_nudge, cmd_note_handoff as cmd_note_handoff,
    )
    from .handoff_cancel_cli import cmd_cancel_handoff as cmd_cancel_handoff
    from .session_inspection_cli import (
        cmd_session_lifecycle as cmd_session_lifecycle, cmd_session_binding as cmd_session_binding,
        cmd_session_recovery as cmd_session_recovery, cmd_session_lineage as cmd_session_lineage,
    )
    from .pr_config import _resolve_repo_remote as _resolve_repo_remote, _pr_flow_profile as _pr_flow_profile
    from .finalize_cli import (
        _post_exit_gate as _post_exit_gate, cmd_post_exit as cmd_post_exit, cmd_finalize as cmd_finalize,
        cmd_push_changes as cmd_push_changes, cmd_create_pr as cmd_create_pr, cmd_attribution_audit as
        cmd_attribution_audit, cmd_mark_complete as cmd_mark_complete,
    )
    from .pr_state_cli import (
        cmd_set_pr as cmd_set_pr, cmd_pr_ready as cmd_pr_ready, cmd_pr_status as cmd_pr_status, cmd_pr_nudge
        as cmd_pr_nudge, cmd_pr_complete as cmd_pr_complete, cmd_pr_abandon as cmd_pr_abandon, cmd_pr_reconcile_creation as cmd_pr_reconcile_creation, cmd_pr_diff as
        cmd_pr_diff, cmd_pr_comment as cmd_pr_comment, cmd_pr_review as cmd_pr_review,
    )
    from .status_cli import cmd_status as cmd_status
    from .status_monitor_cli import cmd_status_monitor as cmd_status_monitor
    from .status_bar_cli import (
        _SEGMENT_STYLE as _SEGMENT_STYLE, _DESCRIPTOR_STYLE_BG as _DESCRIPTOR_STYLE_BG, _find_record_for_path
        as _find_record_for_path, _resolve_remote_default_branch as _resolve_remote_default_branch,
        _detect_upstream_branch as _detect_upstream_branch, _render_status_segment as _render_status_segment,
        _status_segment_json as _status_segment_json, cmd_status_segment as cmd_status_segment,
        _platform_short as _platform_short, _ENV_BG as _ENV_BG, _resolve_machine_alias as
        _resolve_machine_alias, _render_status_context as _render_status_context, cmd_status_context as
        cmd_status_context,
    )
    from .status_updater_cli import (
        _activate_project_for_path as _activate_project_for_path, _resolve_mux_worktree_id as
        _resolve_mux_worktree_id, _activate_project_for_worktree_id as _activate_project_for_worktree_id,
        _slot_superseded as _slot_superseded, _runtime_superseded as _runtime_superseded,
        _background_environment as _background_environment, _spawn_status_updater as _spawn_status_updater,
        cmd_status_updater as cmd_status_updater,
    )
    from .status_monitor_runtime import (
        _status_monitor_enabled as _status_monitor_enabled, _aw_runtime_home as _aw_runtime_home,
        _monitor_lock_path as _monitor_lock_path, _monitor_registry_dir as _monitor_registry_dir,
        _monitor_handoff_claim_root as _monitor_handoff_claim_root, _monitor_handoff_claim_segment as
        _monitor_handoff_claim_segment, _monitor_handoff_claim_path as _monitor_handoff_claim_path,
        _monitor_handoff_claim_created_at as _monitor_handoff_claim_created_at,
        _monitor_handoff_claim_staleness as _monitor_handoff_claim_staleness,
        _monitor_reclaim_stale_handoff_cutover_claim as _monitor_reclaim_stale_handoff_cutover_claim,
        _monitor_claim_handoff_cutover as _monitor_claim_handoff_cutover, _valid_monitor_session as
        _valid_monitor_session, _register_session_for_monitor as _register_session_for_monitor,
        _read_monitor_registry as _read_monitor_registry, _remove_monitor_entry as _remove_monitor_entry,
        _windowless_python as _windowless_python, _spawn_detached as _spawn_detached, _ensure_status_monitor
        as _ensure_status_monitor, _restart_status_monitor as _restart_status_monitor,
        cmd_status_monitor_restart as cmd_status_monitor_restart, cmd_reconcile_sessions as
        cmd_reconcile_sessions, _monitor_mux_set as _monitor_mux_set, _monitor_list_sessions as
        _monitor_list_sessions, _monitor_session_state_handoff_path as _monitor_session_state_handoff_path,
        _monitor_read_session_state_handoff as _monitor_read_session_state_handoff,
        _monitor_pending_handoff_request as _monitor_pending_handoff_request,
    )
    from .status_monitor_reap_stale import cmd_status_monitor_reap_stale as cmd_status_monitor_reap_stale
    from .resolve_machine_cli import (
        _load_remote_machines as _load_remote_machines, _try_machine_handoff as _try_machine_handoff,
        _load_all_machine_keys as _load_all_machine_keys, _new_picker_blocked_by_ssh as
        _new_picker_blocked_by_ssh, _in_ssh_session as _in_ssh_session, _emit_remote_plan_for_env as
        _emit_remote_plan_for_env, _resolve_ssh_alias as _resolve_ssh_alias, _machine_key_for_display as
        _machine_key_for_display,
    )
    from .resolve_launch_cli import (
        _resolve_profile as _resolve_profile, _picker_profile_choice as _picker_profile_choice,
        _validate_profile_assignment_config as _validate_profile_assignment_config, _launch_profile_selection
        as _launch_profile_selection, _apply_assignment_env as _apply_assignment_env, _reflect_assignment as
        _reflect_assignment, _resolve_base_repo as _resolve_base_repo, _resolve_resume as _resolve_resume,
        _resolve_new as _resolve_new,
    )
    from .resolve_picker_cli import (
        _run_picker_housekeeping as _run_picker_housekeeping, _run_new_picker as _run_new_picker,
        _start_picker_monitor_root as _start_picker_monitor_root, _run_machine_menu as _run_machine_menu,
    )
    from .resolve_system_cli import (
        _run_system_menu as _run_system_menu, _system_cleanup as _system_cleanup, _system_update as
        _system_update, _system_status as _system_status, _system_pause as _system_pause,
        _system_worktrees_browse as _system_worktrees_browse,
    )
    from .list_cli import (
        _cmd_list_stream as _cmd_list_stream, _list_records_for_args as _list_records_for_args,
        _filter_list_worktree as _filter_list_worktree, _refresh_list_record as _refresh_list_record,
        _list_error as _list_error, _build_list_json_payload as _build_list_json_payload,
        _warm_list_cache_for_active_project as _warm_list_cache_for_active_project, cmd_list as cmd_list,
    )
    from .claims_cli import (
        _dispatch_assigned_tasks as _dispatch_assigned_tasks, _claim_handoff_actor as _claim_handoff_actor,
        _require_coordination_readiness as _require_coordination_readiness, _emit_coordination_rejection as
        _emit_coordination_rejection, CoordinationReadinessFailure as CoordinationReadinessFailure,
        _coordination_readiness_for_owner_ref as _coordination_readiness_for_owner_ref, _claims_handoff as
        _claims_handoff, _resolve_owner_ref_record_path as _resolve_owner_ref_record_path, _claims_add as
        _claims_add, _claims_mirror_status as _claims_mirror_status, _claims_release as _claims_release,
        _claims_settle as _claims_settle, _claims_sweep as _claims_sweep, _claims_cleanup as _claims_cleanup,
        _claims_orphans as _claims_orphans, _claims_show as _claims_show, cmd_claims as cmd_claims,
    )
    from .follow_ups_cli import (
        _parse_follow_up_refs as _parse_follow_up_refs, _follow_up_to_json as _follow_up_to_json,
        _follow_ups_record_path as _follow_ups_record_path, _follow_ups_show as _follow_ups_show,
        _follow_ups_add as _follow_ups_add, _follow_ups_resolve as _follow_ups_resolve, _follow_ups_dismiss as
        _follow_ups_dismiss, cmd_follow_ups as cmd_follow_ups,
    )
    from .handoff_cli import (
        cmd_handoff_cutover as cmd_handoff_cutover, _restore_before_resume as _restore_before_resume,
        _resolve_codename_anywhere as _resolve_codename_anywhere, cmd_embody as cmd_embody, cmd_handoffs_check
        as cmd_handoffs_check, cmd_handoff_cutover_trigger as cmd_handoff_cutover_trigger,
    )
    from .reap_cli import (
        _enumerate_launcher_shells_posix as _enumerate_launcher_shells_posix, _proc_boot_time as
        _proc_boot_time, reap_orphan_launcher_shells as reap_orphan_launcher_shells, cmd_reap_shells as
        cmd_reap_shells, _remove_managed_worktree as _remove_managed_worktree, sweep_managed_worktrees as
        sweep_managed_worktrees, auto_clean_enabled as auto_clean_enabled, _auto_clean_grace_secs as
        _auto_clean_grace_secs, sweep_finished_session_worktrees as sweep_finished_session_worktrees,
        cmd_reap_sessions as cmd_reap_sessions,
    )
    from .worktree_ops_cli import (
        _slugify as _slugify, cmd_remove_system as cmd_remove_system, cmd_create as cmd_create,
        _resolve_owner_ref as _resolve_owner_ref, _resolve_anchor_owner_ref as _resolve_anchor_owner_ref,
        _claim_from_run_output as _claim_from_run_output, _ensure_anchor_ledger as _ensure_anchor_ledger,
        _journal_run_claim as _journal_run_claim, cmd_run as cmd_run, _sync_one_record as _sync_one_record,
        sync_one as sync_one, finalize_one as finalize_one, cmd_sync as cmd_sync,
    )
    from .reclaim_cli import (
        cmd_reclaim as cmd_reclaim, _perform_remux as _perform_remux, cmd_remux as cmd_remux, reclaim_one as
        reclaim_one, cmd_restart as cmd_restart,
    )
    from .cleanup_gc_cli import (
        _cleanup_one as _cleanup_one, _cleanup_per_item_skip_reason as _cleanup_per_item_skip_reason,
        RevalidationResult as RevalidationResult, _revalidate_cleanup_safety as _revalidate_cleanup_safety,
        cmd_cleanup as cmd_cleanup, _print_gc_orphans as _print_gc_orphans, _print_gc_managed as
        _print_gc_managed, _print_gc_shells as _print_gc_shells, cmd_gc as cmd_gc, cmd_sweep_finished_sessions
        as cmd_sweep_finished_sessions, cmd_sweep_managed as cmd_sweep_managed,
    )
    from .picker_profiles_cli import (
        cmd_picker as cmd_picker, cmd_validate as cmd_validate, cmd_repair as cmd_repair,
    )
    from .maintenance_cli import (
        cmd_hygiene as cmd_hygiene, cmd_dev as cmd_dev, _run_reciprocal_backfill as _run_reciprocal_backfill,
        _run_backfill as _run_backfill, cmd_backfill_sessions as cmd_backfill_sessions, cmd_doctor as
        cmd_doctor, _render_doctor_report as _render_doctor_report, cmd_reconcile_binstubs as
        cmd_reconcile_binstubs, cmd_register_project_entry as cmd_register_project_entry, cmd_anchor_check as
        cmd_anchor_check, cmd_config_migrate as cmd_config_migrate,
    )
    from .doctor_render import render_dropin_registry_report as _render_dropin_registry_report  # noqa: F401 -- lazy compatibility export
    from .installation_cli import (
        _validate_machine_registry as _validate_machine_registry, _INSTRUCTION_MARKER as
        _INSTRUCTION_MARKER, _remove_managed_file as _remove_managed_file, _remove_managed_instruction as
        _remove_managed_instruction, _gh_env_for_repo as _gh_env_for_repo, _deploy_copilot_instructions
        as _deploy_copilot_instructions, _cleanup_stale_instructions as _cleanup_stale_instructions,
        _ensure_ado_pr_cli as _ensure_ado_pr_cli, cmd_install as cmd_install, cmd_register as
        cmd_register, cmd_uninstall as cmd_uninstall,
    )
    from .update_cli import (
        cmd_update as cmd_update, _update_flags as _update_flags, _cmd_update_in_plugin as
        _cmd_update_in_plugin, _project_update_context as _project_update_context, _invocation_update_context
        as _invocation_update_context, _refresh_marketplace as _refresh_marketplace,
        _browse_marketplace_plugins as _browse_marketplace_plugins, _uninstall_one_plugin_payload as
        _uninstall_one_plugin_payload, _update_one_plugin_payload as _update_one_plugin_payload,
        _PluginActivation as _PluginActivation, _RegisteredPluginTarget as _RegisteredPluginTarget,
        _update_registered_plugins as _update_registered_plugins, _registered_plugin_targets as
        _registered_plugin_targets, _module_names as _module_names, _reconcile_registered_runtimes as
        _reconcile_registered_runtimes, _reconcile_one_runtime as _reconcile_one_runtime,
        _fast_forward_project_anchors as _fast_forward_project_anchors, _prune_stale_pivots_after_update as
        _prune_stale_pivots_after_update, _self_entry_present as _self_entry_present,
        _heal_stale_anchor_if_self_missing as _heal_stale_anchor_if_self_missing, _update_modules as
        _update_modules, _find_installed_plugin_dir as _find_installed_plugin_dir, plan_pre_launch as
        plan_pre_launch, cmd_pre_launch as cmd_pre_launch, _build_installer_argv as _build_installer_argv,
        _append_update_if_stale as _append_update_if_stale, cmd_reconcile_plugins as cmd_reconcile_plugins,
        cmd_uninstall_plugins as cmd_uninstall_plugins,
    )
    from .git_cli import (
        _git_usage as _git_usage, _git_resolve_target as _git_resolve_target, _git_positional as
        _git_positional, cmd_git_sync as cmd_git_sync, cmd_git_feature_branch as cmd_git_feature_branch,
        cmd_git_merge_to_feature as cmd_git_merge_to_feature, cmd_git_dispatch as cmd_git_dispatch,
    )
    COMMAND_MAP: dict[str, Callable[[argparse.Namespace], int]]
    cmd_handoff_trace: Callable[[argparse.Namespace], int]

    class _BindExecutionDirectory(Protocol):
        def __call__(self, command: list[str], work_dir: str, error_type: type[Exception], *,
                     passthrough_start: int = 1, native_suffix: Sequence[str] = ()) -> list[str]: ...

    class _NativeOptionTokens(Protocol):
        def __call__(self, command: list[str], *, passthrough_start: int) -> list[str]: ...

    class _AssembleClosureDescriptor(Protocol):
        def __call__(
            self, rec: tracking.WorktreeRecord, info: git_ops.WorktreeStateInfo,
            disposition: CleanupDisposition, *, held_claims: int, open_follow_ups: int,
            evidence_mode: str = "refreshed", evidence_complete: bool = True,
            turn_count: int = 0, repo_fetch_fresh: bool = False, cross_machine_claims: int = 0,
            finalized_checkout_current: bool = False, settled_sessions: int | None = None, now: str | None = None,
            downstream: DownstreamProjection | None = None,
        ) -> ClosureDescriptor: ...


# Subsystem modules and front_door_cli/process_launcher/update_stage/manager_launch_cli
# compatibility re-exports are served lazily via _main_lazy_exports + __getattr__/_need().

# ── Env var helpers ─────────────────────────────────────────────────────
# Operational flags are read from their WORKTREE_* names. The legacy APERTURE_*
# aliases (a copilot-worktrees extraction transition shim) have been removed --
# identity resolves from CWD, never from an ambient env var.

_SESSION_BIND_PROJECT = "AGENT_WORKTREES_BIND_PROJECT"
_SESSION_BIND_WORKTREE = "AGENT_WORKTREES_BIND_WORKTREE_ID"
_SESSION_BIND_SESSION = "AGENT_WORKTREES_BIND_SESSION_ID"
_GOVERNANCE_BACKOFF_SECONDS = 10.0
_SESSION_HANDOFF_TOKEN = "AGENT_WORKTREES_HANDOFF_TOKEN"
_NO_AUTO_CLEAN_ENV = "AGENT_WORKTREES_NO_AUTO_CLEAN"
_AUTO_CLEAN_GRACE_ENV = "AGENT_WORKTREES_AUTO_CLEAN_GRACE_SECS"
_INVOCATION_CWD: Path | None = None
_UPDATE_CONTEXT_ENV = "AGENT_WORKTREES_UPDATE_CONTEXT"
_T = TypeVar("_T")
_P = ParamSpec("_P")

def windowless_daemon_kwargs(**kwargs: bool) -> dict[str, bool | int]:
    _need("_windowless_daemon_kwargs_impl")
    return _windowless_daemon_kwargs_impl(**kwargs)

def _env_get(new_name: str) -> str | None:
    """Read an env var by name (an empty value is treated as unset)."""
    return os.environ.get(new_name) or None


def _env_set(new_name: str, value: str) -> None:
    """Set an env var by name."""
    os.environ[new_name] = value


# ═══════════════════════════════════════════════════════════════════════════
# Default launch -- exec into launch-session.sh when no subcommand given
# ═══════════════════════════════════════════════════════════════════════════


def _fire_launch_resolution_watchdog() -> None:
    """Retain the legacy patch seam while the front-door owner enforces it."""
    _need("front_door_cli")
    front_door_cli.fire_launch_resolution_watchdog(_LAUNCH_RESOLUTION_TIMEOUT_SECS)


# How long cmd_launch's pre-handoff resolution (before it hands the console off
# to launch-session / the direct fallback, where a long or indefinite wait is
# expected and healthy) may run before the watchdog above assumes it is stuck.
# Generous for a cold git call on a slow disk/network, nowhere close to a
# human-perceptible delay for the normal case.
_LAUNCH_RESOLUTION_TIMEOUT_SECS = 180.0




def _age_str(started_at: str) -> str:
    """Format a human-readable age string from an ISO timestamp."""
    try:
        start = datetime.fromisoformat(started_at)
        delta = datetime.now() - start
        minutes = int(delta.total_seconds() / 60)
        if minutes >= 1440:
            return f"{minutes // 1440}d ago"
        if minutes >= 60:
            return f"{minutes // 60}h ago"
        return f"{minutes}m ago"
    except Exception:
        return "?"


def _epoch_or_zero(iso: str) -> float:
    """Parse an ISO timestamp to epoch seconds for sorting (0.0 on failure).

    Handles both the naive-local ``started_at`` form and the UTC ``Z``
    form written to ``workspace.yaml``.  ``datetime.timestamp()`` treats a
    naive value as local time, which matches how ``started_at`` is written.
    """
    if not iso:
        return 0.0
    try:
        s = iso.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _activity_age_str(iso: str) -> str | None:
    """Human-readable age from a session ``updated_at`` (UTC, may end in Z).

    Unlike ``_age_str`` (which expects naive local timestamps), this
    tolerates the ``Z`` suffix and tz-aware values written by the Copilot
    CLI to ``workspace.yaml``.  Returns None when *iso* is empty/unparseable.
    """
    if not iso:
        return None
    try:
        s = iso.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
        minutes = int((now - dt).total_seconds() / 60)
        if minutes < 0:
            minutes = 0
        if minutes >= 1440:
            return f"{minutes // 1440}d ago"
        if minutes >= 60:
            return f"{minutes // 60}h ago"
        return f"{minutes}m ago"
    except Exception:
        return None


def _hosted_session_blocks_cleanup(record: tracking.WorktreeRecord) -> bool:
    """Whether an external session may still depend on this checkout."""
    _need("tracking")
    if (
        getattr(record, "session_backend_opaque", False)
        or getattr(record, "execution_leg_opaque", False)
    ):
        return True
    leg = tracking.derive_execution_leg(record)
    return leg is not None and leg.state in {"active", "unknown"}


def _build_active_paths(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None = None,
    *, copilot_only: bool = True,
) -> set[str]:
    """Build Copilot-active paths; cleanup can request the broader in-use set."""
    _need("reclaim", "sessions")
    from . import local_cache_worker
    if session_ctx is None:
        session_ctx = sessions.scan_sessions_fast(records)
    active = {sessions._normalize_path(p) for p, sids in session_ctx.active_sessions.items() if sids}
    if copilot_only:
        return active
    # Unknown ownership blocks mutation without being reported as ACTIVE.
    active.update(session_ctx.unavailable_paths)
    for rec in records:
        if rec.worktree_path and (_hosted_session_blocks_cleanup(rec) or local_cache_worker.is_active(rec.worktree_path)):
            active.add(sessions._normalize_path(rec.worktree_path))
    # Live multiplexer sessions (independent of lock files), batched.
    mux_sessions = sessions._list_mux_sessions()
    if mux_sessions is not None:
        for rec in records:
            if rec.worktree_path and sessions.mux_session_name(rec.worktree_id) in mux_sessions:
                active.add(sessions._normalize_path(rec.worktree_path))
    else:
        # Unknown presence is not activity; cleanup has its own refusal gates.
        # Cleanup retains positive occupancy hints when listing is unavailable.
        for rec in records:
            if not rec.worktree_path:
                continue
            hint = _fresh_mux_live_hint(rec)
            if hint is True:
                active.add(sessions._normalize_path(rec.worktree_path))
            elif cast(ModuleType, getattr(sessions, "platform")).system() != "Windows" and sessions.has_mux_session(rec.worktree_id):
                active.add(sessions._normalize_path(rec.worktree_path))
    # #4057/#1416 bare-resume blind spot: a bare-resumed Copilot (cwd=home) is
    # invisible to BOTH the lock scan above (its session isn't registered under
    # the worktree) and the mux batch (it has no mux), so union in the cached
    # ``bound_live`` hint -- reconciled OFF the hot path by
    # ``data_local.reconcile_bound_live`` via the authoritative machine-wide
    # ``reclaim.resolve_bound_copilots`` scan -- when FRESH and True. Strictly
    # ADDITIVE (only ever ADDS a worktree to the active set), so a stale/false
    # bound hint can never hide a live mux/lock the checks above found, and a
    # never-reconciled record (hint None) is a no-op.
    for rec in records:
        if rec.worktree_path and _fresh_bound_live_hint(rec) is True:
            active.add(sessions._normalize_path(rec.worktree_path))
    # #4272 bridge-lock layer: a bridge-owned Copilot writes a provable-liveness
    # ``bridge.lock`` carrying its worktree id, so union in every worktree with a
    # live one -- the cheap, cwd-independent, file-first successor to the
    # off-hot-path bound_live reconciler for the #1416 bare-session case. Additive
    # + best-effort (an empty set on any hiccup).
    try:
        bridge_live = reclaim.live_bridge_worktrees()
    except Exception:
        bridge_live = set()
    if bridge_live:
        for rec in records:
            if rec.worktree_path and rec.worktree_id in bridge_live:
                active.add(sessions._normalize_path(rec.worktree_path))
    return active


# #4057: how long a cached ``mux_live`` stamp is trusted as a populate hint.
_MUX_LIVE_HINT_TTL_SECS = 600


def _fresh_mux_live_hint(rec: tracking.WorktreeRecord) -> bool | None:
    """The record's cached mux-liveness, iff still fresh; else None.

    Returns ``True``/``False`` when the record carries a ``mux_live`` stamp whose
    ``mux_live_at`` is within :data:`_MUX_LIVE_HINT_TTL_SECS`, otherwise ``None``
    (absent or stale -- caller should verify live). Never raises.
    """
    live = getattr(rec, "mux_live", None)
    if live is None:
        return None
    stamped = getattr(rec, "mux_live_at", None)
    if not stamped:
        return None
    try:
        dt = datetime.fromisoformat(str(stamped))
    except (ValueError, TypeError):
        return None
    now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
    if (now - dt).total_seconds() > _MUX_LIVE_HINT_TTL_SECS:
        return None
    return bool(live)


# #4057/#1416: how long a cached ``bound_live`` stamp is trusted as a populate
# hint (the bare-resume Active surfacing). Same budget as the mux hint.
_BOUND_LIVE_HINT_TTL_SECS = 600


def _fresh_bound_live_hint(rec: tracking.WorktreeRecord) -> bool | None:
    """The record's cached bound-Copilot liveness, iff still fresh; else None.

    Returns ``True``/``False`` when the record carries a ``bound_live`` stamp
    whose ``bound_live_at`` is within :data:`_BOUND_LIVE_HINT_TTL_SECS`, otherwise
    ``None`` (absent/Unknown or stale). The bound signal is reconciled OFF the hot
    path (``data_local.reconcile_bound_live``); populate only ever *reads* this
    cached hint -- it never scans or writes. Never raises.
    """
    live = getattr(rec, "bound_live", None)
    if live is None:
        return None
    stamped = getattr(rec, "bound_live_at", None)
    if not stamped:
        return None
    try:
        dt = datetime.fromisoformat(str(stamped))
    except (ValueError, TypeError):
        return None
    now = datetime.now(dt.tzinfo) if dt.tzinfo is not None else datetime.now()
    if (now - dt).total_seconds() > _BOUND_LIVE_HINT_TTL_SECS:
        return None
    return bool(live)


def _classify_records(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None = None,
    *,
    daemon_filters: dict[str, Any] | None = None,
    cleanup_owner: ObservationOwner | None = None,
    deadline: Any = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Classify each worktree's git state, keyed by worktree id.

    Mirrors the cleanup/picker classification loop so ``list --json --classify``
    emits the same ``state`` the status segment and picker use -- including the
    session-derived ``CONVO`` refinement of ``UNUSED`` (a clean, commit-less
    worktree whose session held conversation turns), applied here via
    :func:`git_ops.refine_state_with_session` when a ``session_ctx`` is given.
    Classification runs **where git access exists** -- so a remote machine
    carries its own worktree states in ``list --json`` over SSH (the local
    picker cannot git-classify a remote worktree). No fetch (``behind`` reflects
    the last fetch); ~5 git calls per existing worktree, hence opt-in.

    Resident-daemon fast path (Phase 4d, #2323): when ``daemon_filters`` names
    the exact ``status_filter``/``platform_filter``/``all`` values the caller
    used to resolve ``records`` (only ``list --json --classify`` opts in), this
    first tries the resident status-monitor's classify daemon (see
    :mod:`classify_daemon`) via the full boot-wait sequence
    (:func:`classify_daemon.classify_with_boot`) -- booting one via
    :func:`_ensure_status_monitor` when none is currently publishing a
    classify endpoint, waiting up to ``classify_daemon.BOOT_WAIT_S`` -- so
    concurrent classify passes for the same project + filter set coalesce
    onto one resident execution instead of each independently racing the
    lease below. ``daemon_filters=None`` (every other caller) skips the
    daemon entirely -- unchanged behavior. Any miss (no resident monitor,
    boot-wait timeout, unreachable, past its deadline, an error resolving the
    project, or -- critically -- a successful-but-malformed/incomplete
    response whose worktree-id set doesn't match ``records`` exactly) falls
    through to the lease-guarded path exactly as if no daemon existed; a
    partial or garbled daemon answer is never trusted over rendering nothing
    for an affected row.

    Guarded by a per-project :class:`single_instance_lease.SingleInstance`
    (plugin-process-hygiene Phase 4c, #2315): this is the shared entry point
    behind BOTH the Picker's in-process classify pass and a standalone
    ``list --json --classify`` invocation, so two independently-launched
    callers for the same project can otherwise race this same batch of ~5
    git-calls-per-worktree concurrently -- observed live as a Worktree Manager
    display flicker (a row's ``state`` transiently absent mid-race renders a
    generic, potentially wrong heuristic instead of its last-known-correct
    value). A caller that loses the race waits (bounded) for the winner to
    finish, then re-reads its repaired session-render cache -- see
    :func:`_classify_records_wait_then_cache` -- rather than computing its own
    competing pass or rendering a worse answer than before. The lease is
    advisory only: any lease-layer failure (not contention) degrades to
    classifying live, exactly as before this guard existed.
    """
    _need("cfg", "git_ops")
    dl_kw: dict[str, Any] = {"deadline": deadline} if deadline is not None else {}
    if deadline is not None and deadline.expired():
        return {rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN) for rec in records}
    if cleanup_owner is not None and git_ops._windows_observation():
        return _classify_records_live(records, session_ctx, cleanup_owner=cleanup_owner, **dl_kw)
    if daemon_filters is not None:
        try:
            project = cfg.project_name()
        except Exception:
            project = ""
        if project:
            from . import classify_daemon
            from . import locks as _locks
            # Stage D: resolve via _self_override (cluster-free; test override safe).
            from . import status_monitor_runtime as _smr

            _monitor_lock_path = _self_override("_monitor_lock_path", _smr._monitor_lock_path)
            _ensure_status_monitor = _self_override("_ensure_status_monitor", _smr._ensure_status_monitor)
            _status_monitor_enabled = _self_override("_status_monitor_enabled", _smr._status_monitor_enabled)

            key = "|".join(
                (
                    project,
                    str(daemon_filters.get("status_filter")),
                    str(daemon_filters.get("platform_filter")),
                    str(bool(daemon_filters.get("all"))),
                )
            )
            payload = {"project": project, **daemon_filters}
            expected_ids = {rec.worktree_id for rec in records}

            def _fallback() -> dict[str, Any]:
                return _serialize_classify_map(
                    _classify_records_lease_guarded(records, session_ctx, **dl_kw)
                )

            raw = classify_daemon.classify_with_boot(
                read_lock_data=lambda: _locks.read_lock(_monitor_lock_path()),
                # Test-only disabling suppresses boot, not use of a live monitor.
                ensure_monitor=_ensure_status_monitor if _status_monitor_enabled() else None,
                key=key,
                payload=payload,
                fallback=_fallback,
                **dl_kw,
            )
            try:
                decoded = _deserialize_classify_map(raw, strict=True)
            except Exception:
                decoded = None
            if decoded is not None and set(decoded) == expected_ids:
                return decoded
            # The daemon answered, but with a shape/id-set mismatch (a
            # different-version daemon, a partial compute, or corruption in
            # transit) -- never render a partial/garbled state_map. Re-run
            # the unchanged lease-guarded path directly, exactly as if the
            # daemon had never answered at all.
            return _classify_records_lease_guarded(records, session_ctx, **dl_kw)
    return _classify_records_lease_guarded(records, session_ctx, **dl_kw)


def _serialize_classify_map(
    state_map: dict[str, git_ops.WorktreeStateInfo],
) -> dict[str, dict[str, Any]]:
    """Wire-serialize a classify result for the coalescing daemon's protocol."""
    _need("dataclasses")
    return {wt_id: dataclasses.asdict(info) for wt_id, info in state_map.items()}


def _deserialize_classify_map(
    raw: dict[str, Any], *, strict: bool = False
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Inverse of :func:`_serialize_classify_map`.

    ``strict=False`` (the default) is tolerant of a malformed entry (skipped
    rather than raised). ``strict=True`` raises on the first malformed entry
    instead -- used by :func:`_classify_records`'s daemon fast path, which
    must treat *any* shape problem as a daemon miss (triggering its own
    lease-guarded re-run) rather than silently rendering a partial result.
    """
    _need("git_ops")
    out: dict[str, git_ops.WorktreeStateInfo] = {}
    if not isinstance(raw, dict):
        if strict:
            raise ValueError("classify daemon result is not a dict")
        return out
    for wt_id, info_dict in raw.items():
        if not isinstance(info_dict, dict):
            if strict:
                raise ValueError(f"classify daemon result for {wt_id!r} is not a dict")
            continue
        try:
            state = git_ops.WorktreeState(info_dict.get("state"))
        except ValueError:
            if strict:
                raise
            state = git_ops.WorktreeState.UNKNOWN
        try:
            out[wt_id] = git_ops.WorktreeStateInfo(
                state=state,
                ahead=int(info_dict.get("ahead") or 0),
                behind=int(info_dict.get("behind") or 0),
                dirty=int(info_dict.get("dirty") or 0),
                title=str(info_dict.get("title") or ""),
                current_branch=info_dict.get("current_branch"),
                branch_drift=bool(info_dict.get("branch_drift", False)),
            )
        except (TypeError, ValueError):
            if strict:
                raise
            continue
    return out


def _classify_records_lease_guarded(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None = None,
    *,
    deadline: Any = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """The pre-#2323 lease-guarded classify path, factored out so
    :func:`_classify_records`'s daemon fast path can fall back to it
    directly."""
    _need("cfg", "git_ops")
    if deadline is not None and deadline.expired():
        return {rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN) for rec in records}
    dl_kw: dict[str, Any] = {"deadline": deadline} if deadline is not None else {}
    try:
        lock_dir = cfg.project_dir()
    except Exception:
        lock_dir = None
    if lock_dir is None:
        return _classify_records_live(records, session_ctx, **dl_kw)

    from single_instance_lease import AlreadyRunningError, SingleInstance
    service = "classify"  # marketplace-isolation: allow legacy-compatibility
    lease = SingleInstance(lock_dir, service=service)
    try:
        lease.acquire()
    except AlreadyRunningError:
        wait_kw: dict[str, Any] = {"timeout": deadline.capped(15.0)} if deadline is not None else {}
        return _classify_records_wait_then_cache(records, session_ctx, lease, **wait_kw)
    except OSError:
        # The lease layer itself failed (e.g. can't create the lock file) --
        # never let an advisory optimization block correctness.
        return _classify_records_live(records, session_ctx, **dl_kw)
    try:
        return _classify_records_live(records, session_ctx, **dl_kw)
    finally:
        lease.release()


def _classify_daemon_compute(kind: str, payload: dict[str, Any], *, cleanup_owner: ObservationOwner | None = None) -> dict[str, Any]:
    """Resident classify daemon's ``compute`` callback (Phase 4d, #2323).

    Runs inside the resident status-monitor process. Resolves + classifies
    the named project's own records entirely here from ``payload``'s
    identity + filters -- never trusts records serialized by a caller (see
    :mod:`classify_daemon`'s own module docstring for the contract). Mirrors
    ``_list_records_for_args``'s exact filter semantics (including the
    existing-worktree-with-a-``.git``-dir check unless ``all`` is set) so a
    caller gets an identical result whether or not the daemon answered it.
    Any exception here propagates to the coalescing server, which surfaces
    it to every joined caller -- each caller's own
    :func:`classify_daemon.classify_via_daemon` treats that identically to
    "no daemon" and runs its own fallback, so a daemon-side bug degrades to
    correctness, never a wrong answer.
    """
    _need("cfg", "git_ops", "sessions", "tracking")
    project = str(payload.get("project") or "")
    if not project:
        raise ValueError("classify request missing project")
    status_filter = payload.get("status_filter")
    platform_filter = payload.get("platform_filter")
    tracking_path = cfg.project_dir(project) / "worktrees"
    records = tracking.list_records(
        tracking_path,
        status_filter=status_filter,
        platform_filter=platform_filter,
    )
    if not payload.get("all"):
        records = [
            r
            for r in records
            if r.worktree_path
            and Path(r.worktree_path).exists()
            and (Path(r.worktree_path) / ".git").exists()
        ]
    if cleanup_owner is not None and cleanup_owner.observation_blocked(project):
        return _serialize_classify_map({
            rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
            for rec in records
        })
    session_ctx = sessions.scan_sessions_fast(records)
    config = cfg.load_config(path=cfg.project_dir(project) / "config.yaml", project=project)
    repo = config.default_repo
    def observe() -> dict[str, git_ops.WorktreeStateInfo]:
        return _classify_records_live(records, session_ctx, repo=repo)
    from . import push_timeout
    try:
        state_map = (
            cleanup_owner.run_observation(project, repo.anchor, None, observe)
            if cleanup_owner is not None else observe()
        )
    except (push_timeout.ObservationCleanupError, push_timeout.ObservationCleanupPending):
        if cleanup_owner is None:
            raise
        state_map = {
            rec.worktree_id: git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
            for rec in records
        }
    return _serialize_classify_map(state_map)


# worktree_status_audit / worktree_status_compute re-exports are served lazily via _main_lazy_exports.


def _classify_records_live(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None = None,
    *,
    repo: cfg.RepoConfig | None = None,
    cleanup_owner: ObservationOwner | None = None,
    deadline: Any = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """The actual ~5-git-calls-per-worktree batch classification.

    Factored out of :func:`_classify_records` so the lease wrapper can call it
    only when it actually won the race; a losing caller never reaches this.
    """
    _need("cfg", "git_ops")
    if cleanup_owner is not None and git_ops._windows_observation():
        from .push_timeout import ObservationCleanupPending
        project = cfg.project_name()
        if cleanup_owner.observation_blocked(project):
            raise ObservationCleanupPending("classification cleanup pending")
        selected_repo = repo if repo is not None else cfg.load_config().default_repo
        return cleanup_owner.run_observation(
            project, selected_repo.anchor, None,
            lambda: _classify_records_live(records, session_ctx, repo=selected_repo, deadline=deadline),
        )
    if repo is None:
        repo = cfg.load_config().default_repo
    active_paths = _build_active_paths(records, session_ctx)
    state_map: dict[str, git_ops.WorktreeStateInfo] = {}
    for rec in records:
        if deadline is not None and deadline.expired():
            state_map[rec.worktree_id] = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.UNKNOWN)
            continue
        state_map[rec.worktree_id] = _classify_one_record(
            rec, repo=repo, active_paths=active_paths, session_ctx=session_ctx
        )
    return state_map


def _classify_records_wait_then_cache(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None,
    lease: SingleInstance,
    *,
    timeout: float = 15.0,
    poll: float = 0.25,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Wait for the lease winner, then answer from its repaired cache.

    Polls the same lease non-blockingly (the library has no blocking-wait
    primitive) until it becomes free -- meaning the winner released it, i.e.
    finished its pass and (best-effort) stamped the session-render cache --
    or ``timeout`` elapses. Either way, answers from **cache**, never by
    running a competing live classification: a timeout degrades to whatever is
    currently cached (possibly still the pre-race value), which is never worse
    than what this caller had before, unlike the "state absent -> WIP" fallback
    it replaces.
    """
    from single_instance_lease import AlreadyRunningError

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            lease.acquire()
        except AlreadyRunningError:
            time.sleep(poll)
            continue
        else:
            lease.release()  # We don't do the work; just detected completion.
            break
    return _classify_from_cache(records, session_ctx)


def _classify_from_cache(
    records: list[tracking.WorktreeRecord],
    session_ctx: sessions.SessionContext | None = None,
) -> dict[str, git_ops.WorktreeStateInfo]:
    """Build a classification map from each record's on-disk cached state.

    Re-reads every record fresh (not the possibly-stale in-memory copy the
    caller already held before waiting) so a just-completed winner's stamp is
    visible. Degrades to ``UNKNOWN`` only when a record has genuinely never
    been classified before -- never invents ``WIP`` or another guessed state.
    """
    _need("cfg", "git_ops", "tracking")
    out: dict[str, git_ops.WorktreeStateInfo] = {}
    for rec in records:
        try:
            fresh = tracking.load_record(cfg.tracking_dir() / f"{rec.worktree_id}.yaml")
        except Exception:
            fresh = rec
        cached = fresh.git_state
        if cached:
            try:
                state = git_ops.WorktreeState(cached)
            except ValueError:
                state = git_ops.WorktreeState.UNKNOWN
        elif fresh.status == "finalized":
            state = git_ops.WorktreeState.COMPLETED
        else:
            state = git_ops.WorktreeState.UNKNOWN
        if session_ctx is not None:
            state = git_ops.refine_state_with_session(state, fresh.session_turns or 0)
        out[rec.worktree_id] = git_ops.WorktreeStateInfo(state=state)
    return out


def _classify_one_record(
    rec: tracking.WorktreeRecord,
    *,
    repo: cfg.RepoConfig,
    active_paths: set[str],
    session_ctx: sessions.SessionContext | None = None,
) -> git_ops.WorktreeStateInfo:
    """Classify one worktree's git state -- the per-record body of
    :func:`_classify_records`, factored out so the streaming list
    (:func:`_cmd_list_stream`) can emit classification progressively, one
    worktree at a time, instead of computing the whole batch before any row is
    sent. ``repo`` / ``active_paths`` are hoisted out of the per-record loop by
    the caller (they are the same for every record)."""
    _need("sessions")
    from . import worktree_git_facts

    turns = 0
    if session_ctx is not None:
        turns = session_ctx.turn_count.get(sessions._normalize_path(rec.worktree_path), 0,)
    return worktree_git_facts.compute(
        rec,
        repo=repo,
        fetch=False,
        active_paths=active_paths,
        session_turns=turns,
        tracking_override=worktree_git_facts.apply_tracking_override,
    )


def _make_pr_lookup(config: cfg.Config) -> Callable[[str, int], PullResult | None]:
    """Build a ``lookup(repo, number) -> PullResult|None`` over the configured
    provider, for prune PR-state reconciliation. Returns None-yielding on any
    error so reconciliation is best-effort (keeps the local state)."""
    from . import providers

    prcfg = config.default_repo.pr
    api_base = getattr(prcfg, "api_base", "") or ""

    def lookup(repo: str, number: int) -> PullResult | None:
        try:
            token = providers.account_token_for_slug(repo, prcfg)
        except providers.ProviderError as exc:
            output.warn(str(exc))
            return None
        try:
            provider = providers.get_provider(prcfg.provider)
            return provider.get_pull(repo, number, api_base=api_base, token=token)
        except Exception:
            return None

    return lookup


# ═══════════════════════════════════════════════════════════════════════════
# resolve -- JSON launch plan (Python exits before Copilot starts)
# ═══════════════════════════════════════════════════════════════════════════


def _emit_plan(plan: dict[str, Any]) -> None:
    """Write the JSON launch plan to the real stdout (not the swapped one).

    For exec actions, injects COPILOT_CUSTOM_INSTRUCTIONS_DIRS pointing
    to the project dir so machine+repo-specific instructions are loaded
    without polluting other repos on the same machine.
    """
    _need("cfg")
    project = cfg.active_project()
    if project:
        plan.setdefault("project", project)
    if plan.get("action") == "exec":
        env = plan.setdefault("env", {})
        env.setdefault("COPILOT_CUSTOM_INSTRUCTIONS_DIRS", str(cfg.project_dir()))
    payload = json.dumps(plan) + "\n"
    output.write_real_stdout(payload)


# ═══════════════════════════════════════════════════════════════════════════
# JSON output helpers -- shared by all --json modes
# ═══════════════════════════════════════════════════════════════════════════

# _JSON_SCHEMA_VERSION moved to output.py (module-size split); re-exported
# here as a schema-version compatibility constant only. _json_output/
# _json_error are NOT re-exported here -- every caller imports output
# directly and calls output._json_output/_json_error (see
# docs/patterns/compatibility-root-decoupling.md); do not reintroduce a
# root alias for them.
_JSON_SCHEMA_VERSION = output._JSON_SCHEMA_VERSION

def _sync_status_tag(info: git_ops.WorktreeStateInfo) -> str:
    """Build the picker's inline sync tag (``↑ahead`` / ``↓behind``).

    Surfaces stale worktrees (``↓N``) at a glance so they can be updated
    before resuming.  Counts reflect the last fetch.

    For a COMPLETED worktree the ahead-count is misleading: its content is
    already on the default branch (git-cherry / blob comparison confirmed
    it), but a squash-merge leaves the local branch carrying the pre-squash
    commits, so the raw ``ahead`` stays > 0.  Suppress the ``↑ahead`` half
    there so a merged-but-not-yet-cleaned worktree no longer renders as
    diverged (#1106).
    """
    _need("git_ops")
    show_ahead = bool(info.ahead) and info.state != git_ops.WorktreeState.COMPLETED
    if show_ahead and info.behind:
        return f" ↑{info.ahead}↓{info.behind}"
    if info.behind:
        return f" ↓{info.behind}"
    if show_ahead:
        return f" ↑{info.ahead}"
    return ""


# _controller_metadata / _controller_findings moved to tracking.py; served lazily via _main_lazy_exports.


def _worktree_to_dict(
    rec: tracking.WorktreeRecord,
    *,
    state_info: git_ops.WorktreeStateInfo | None = None,
    mux_info: sessions.MuxInfo | None = None,
    session_ctx: sessions.SessionContext | None = None,
    bare_orphan_wts: set[str] | None = None,
    bridge_live_wts: set[str] | None = None,
    include_profile_assignment_history: bool = False,
    current_only: bool = False,
    claim_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
    downstream_observation: Observation | None = None,
) -> dict[str, Any]:
    """Serialize a WorktreeRecord to a JSON-friendly dict.

    If ``state_info`` is provided, includes git-derived classification
    (state, ahead, behind, dirty) alongside the tracking status.

    If ``mux_info`` is provided, includes multiplexer session status
    (existence and attached client count).

    If ``session_ctx`` is provided, includes session-derived metrics
    (turn_count, session_count, latest_summary), plus
    ``session_head_mismatch``/``_scanned_id`` (#3307 Phase 7) when the head
    disagrees with the session most-recently touched on disk.

    If ``bare_orphan_wts`` is provided (the set of worktree ids that host a
    **bare**/un-muxed bound Copilot, from :func:`reclaim.bare_orphan_worktree_ids`),
    a matching record is flagged ``session_bare_orphan`` so the picker can mark
    the row -- a Copilot invisible to the mux fleet view (#93).
    """
    _need("_controller_findings", "_controller_metadata", "charter_metadata", "effort_focus", "git_ops", "pr_ops", "profile_assignment", "prune", "reciprocal_presentation", "sessions", "startup_policy", "tracking", "tracking_lifecycle")
    d: dict[str, Any] = {
        "id": rec.worktree_id,
        "branch": rec.branch,
        "path": rec.worktree_path,
        "repo": rec.repo,
        **rec.machine_fields,
        "status": rec.status,
        "started_at": rec.started_at,
        "title": rec.title,
        "resume_count": rec.resume_count,
    }
    # #3307 Phase 3: the timestamp of the worktree's most recent actual
    # resume (``tracking.py``'s ``last_resumed_at``, updated whenever a
    # session is genuinely resumed) -- distinct from ``started_at`` (when the
    # worktree was FIRST created). The Picker's Recent-section sort needs this
    # to rank by real recency-of-use rather than original creation age; a
    # never-resumed worktree simply omits the field (callers fall back to
    # ``started_at``).
    for field in ("last_resumed_at", "codename", "creation_nonce"):
        if value := getattr(rec, field):
            d[field] = value
    # Session ownership is durable record state, not live-scan enrichment.
    # Cache-only Picker rows must therefore carry the registered session count
    # and current head before any events/mux/process scan runs.  The head is the
    # asserted succession pointer; a newer transcript timestamp or a surviving
    # predecessor mux must never replace it.
    registered_sessions = getattr(rec, "sessions", None)
    if registered_sessions is not None:
        d["session_count"] = len(registered_sessions)
    if head_session := tracking_lifecycle.listing_head_session(rec, d):
        d["last_session_id"] = head_session
    if rec.execution_leg_opaque or rec.session_backend_opaque:
        # Legacy ``session_backend:`` opaque records still surface through the
        # generic execution-leg envelope so callers never branch on the old key.
        d["execution_leg"] = {"opaque": True, "state": "unknown"}
        d["execution_leg_live"] = True
    else:
        execution_leg = tracking.derive_execution_leg(rec)
        if execution_leg is not None:
            d["execution_leg"] = execution_leg.to_dict()
            d["execution_leg_live"] = execution_leg.state in {"active", "unknown"}
            if not head_session and execution_leg.state != "disposed":
                session_id = execution_leg.blob.get("session_id")
                if isinstance(session_id, str) and session_id:
                    d["last_session_id"] = session_id
    if rec.completed_at:
        d["completed_at"] = rec.completed_at
    if rec.kind in tracking.MANAGED_KINDS:
        d["kind"] = rec.kind
        if rec.owner:
            d["owner"] = rec.owner
    # #2668: expose the two orthogonal marks (resolved, so consumers read a
    # concrete value without re-deriving from kind) + whether the everyday
    # Picker/cockpit hides this worktree.
    d["interface"] = rec.resolved_interface
    d["origin"] = rec.resolved_origin
    if not rec.checkout_managed:
        d["checkout_managed"] = False
    d["picker_hidden"] = rec.is_picker_hidden
    if rec.bound_agent:
        d["bound_agent"] = rec.bound_agent
    if rec.sparse_mode:
        d["sparse_mode"] = rec.sparse_mode
    if rec.sparse_paths:
        d["sparse_paths"] = list(rec.sparse_paths)
    if rec.dispatch_attempt is not None:
        d["dispatch_attempt"] = rec.dispatch_attempt.to_dict()
    # worktree-status-core: the agent-asserted disposition overlay so the Picker
    # can render a follow-up glyph + summary and feed the prune verdict. Absent
    # summary/status_note_at stay off the dict to keep it lean for un-annotated
    # worktrees; follow_up is always present (a plain bool the picker reads).
    effort_state = None
    if rec.active_effort is not None:
        effort_state = effort_focus.inspect_effort(Path(rec.worktree_path), rec.active_effort)
        d["active_effort"] = effort_state.to_dict()
    charter_metadata.attach_charter(d, rec)
    startup_policy.attach_startup_state(d, rec)
    d["follow_up"] = rec.follow_up or bool(effort_state and effort_state.active)
    if rec.paused:
        d["paused"] = True
    effective_summary = (
        effort_state.summary if effort_state is not None and effort_state.active else rec.summary
    )
    if effective_summary:
        d["summary"] = effective_summary
    if rec.status_note_at:
        d["status_note_at"] = rec.status_note_at
    # #3307 worktrees-pivot-ux-overhaul follow-up: the agent-asserted CURRENT
    # sub-task, distinct from summary/title -- see ``tracking.set_disposition``'s
    # own docstring for the cadence contract. Absent stays off the dict, same
    # as summary above.
    if rec.activity:
        d["activity"] = rec.activity
    if rec.activity_at:
        d["activity_at"] = rec.activity_at
    # #2178: expose the bridge caller-worktree pointer so the Picker can offer
    # "Jump to caller" from a bridge worktree.
    if rec.caller_worktree:
        d["caller_worktree"] = rec.caller_worktree
    controller_findings: list[dict[str, object]] = []
    if rec.controllers or rec.controller_revision:
        d["controller_revision"] = rec.controller_revision
        d["controllers"] = _controller_metadata(rec)
        controller_findings = _controller_findings(rec)
        d["controller_findings"] = controller_findings
    d["reciprocal_relation"] = reciprocal_presentation.derive(rec, controller_findings,)
    # Full ledgers remain explicit inspection, not current-state projection.
    if rec.owner_ref:
        d["owner_ref"] = rec.owner_ref
    # citadel paired -harness/-knowledge lifecycle (#957): expose the pair
    # linkage so the Picker can annotate/aggregate the two rows as a pair.
    # Emitted only when paired, keeping the envelope lean for the common case.
    if rec.pair_id:
        d["pair_id"] = rec.pair_id
    if rec.pair_role:
        d["pair_role"] = rec.pair_role
    if rec.pair_ref:
        d["pair_ref"] = rec.pair_ref
    if rec.pair_kind:
        d["pair_kind"] = rec.pair_kind
    if rec.resources and not current_only:
        d["resources"] = [
            c.to_public_dict()
            for c in rec.resources
        ]
    if getattr(rec, "profile_assignments", None):
        current_assignment = profile_assignment.assignment_for_session(
            rec, rec.resolved_head_session
        )
        d["current_profile_assignment"] = (
            profile_assignment.metadata(current_assignment)
            if current_assignment is not None
            else None
        )
        if include_profile_assignment_history and not current_only:
            d["profile_assignments"] = [
                profile_assignment.metadata(assignment) for assignment in rec.profile_assignments
            ]
            d["latest_profile_assignment"] = profile_assignment.metadata(
                rec.profile_assignments[-1]
            )
    if state_info is not None:
        d["state"] = state_info.state.value
        d["ahead"] = state_info.ahead
        d["behind"] = state_info.behind
        d["dirty"] = state_info.dirty
        if state_info.branch_drift and state_info.current_branch:
            d["current_branch"] = state_info.current_branch
            d["branch_drift"] = True
        # Authoritative maintenance hints (single source of truth: prune.py +
        # git_ops.can_fast_forward), so the picker's Cleanup/Sync scope dialogs
        # never re-derive eligibility from display heuristics. The bucket is
        # flag-independent; the executor still re-checks safety per worktree.
        _turns = (
            session_ctx.turn_count.get(sessions._normalize_path(rec.worktree_path), 0)
            if session_ctx is not None
            else 0
        )
        _disposition = prune.cleanup_disposition(
            rec,
            state_info,
            turn_count=_turns,
            claimant_alive=_local_claimant_alive,
            paired_sibling_final=prune.default_paired_sibling_final,
        )
        d["cleanup_bucket"] = _disposition.bucket
        # A local, fetch-free classification never confirms upstream freshness.
        _fetch_fresh = state_info.fetch_requested and not state_info.fetch_failed
        if _fetch_fresh:
            # Phase 9: this call's own fresh fetch also counts as current
            # evidence for every OTHER worktree of this repo -- record it in
            # the repo-scoped ledger rather than letting only this call
            # benefit from it.
            cast(Callable[[str], None], getattr(tracking, "record_repo_fetch_confirmed"))(rec.repo)
        from . import downstream_obligations, finalized_checkout, session_lease
        assemble_closure_descriptor: _AssembleClosureDescriptor = getattr(prune, "assemble_closure_descriptor")
        d["closure"] = assemble_closure_descriptor(
            rec,
            state_info,
            _disposition,
            held_claims=session_lease.effective_held_claim_count(rec), settled_sessions=session_lease.effective_settled_session_count(rec),
            open_follow_ups=cast(Callable[[tracking.WorktreeRecord], int], getattr(tracking, "effective_open_follow_up_count"))(rec),
            evidence_mode="refreshed" if _fetch_fresh else "cached",
            turn_count=_turns, repo_fetch_fresh=cast(Callable[[str], bool], getattr(tracking, "is_repo_fetch_fresh"))(rec.repo),
            cross_machine_claims=prune.cross_machine_claim_count(rec),
            downstream=downstream_obligations.project(
                rec, state_info.state, observation=downstream_observation,
            ),
            finalized_checkout_current=(
                (not git_ops._windows_observation() or state_info.state != git_ops.WorktreeState.UNKNOWN)
                and finalized_checkout.matches(rec)
            ),
        ).to_dict()
        d["ff_eligible"] = (
            git_ops.can_fast_forward(state_info)
            and state_info.state != git_ops.WorktreeState.ACTIVE
        )
    if mux_info is not None and not getattr(mux_info, "observed", True):
        d["mux_observation_unavailable"] = True
        if rec.mux_live is not None:
            d["mux_last_known"] = {"present": rec.mux_live, "observed_at": rec.mux_live_at}
    elif mux_info is not None:
        d["mux_session"] = mux_info.exists
        d["mux_clients"] = mux_info.clients
        d["mux_attached"] = mux_info.attached
    if session_ctx is not None:
        norm = sessions._normalize_path(rec.worktree_path)
        d["turn_count"] = session_ctx.turn_count.get(norm, 0)
        d["message_activity"] = {"version": 1, "last_message_at": session_ctx.last_message_at.get(norm)}
        # Legacy records with no registry retain the scan-derived count.  Once
        # a registry exists, its journal is authoritative even when a session
        # directory is temporarily unavailable.
        if registered_sessions is None:
            d["session_count"] = session_ctx.session_count.get(norm, 0)
        # #3307 Phase 7 (dotfiles#1298): the asserted head ALWAYS wins for
        # resumability (unchanged above); a worktree whose head disagrees
        # with the session actually most-recently touched on disk
        # (``session_ctx.last_session_id``, GH #198's scan) is a real
        # inconsistency worth surfacing (e.g. a resumed session landing on
        # a stale predecessor). Purely additive -- never changes which
        # session ``last_session_id`` resolves to.
        scanned_sid = session_ctx.last_session_id.get(norm)
        if head_session and scanned_sid and scanned_sid != head_session:
            d["session_head_mismatch"] = True
            d["session_head_mismatch_scanned_id"] = scanned_sid
        # two-step-restore: the session id(s) currently held by a live
        # ``inuse.<pid>.lock`` (a bound Copilot process -- mux OR bare), and the
        # current durable head for this worktree. The Picker shows the head id
        # (so the operator can ``/resume`` it manually) and gates the Reclaim
        # action on a live lock. The explicit Boolean also qualifies a negative
        # observation; live IDs remain omitted when absent.
        _live_ids = session_ctx.active_sessions.get(norm) or []
        lock_unavailable = norm in session_ctx.unavailable_paths
        d["session_lock_live"] = True if _live_ids else None if lock_unavailable else False
        if lock_unavailable:
            d["session_lock_observation_unavailable"] = True
            d["ff_eligible"] = False
        if _live_ids:
            d["live_session_ids"] = list(_live_ids)
        # Stale-lock residue: ``inuse.<pid>.lock`` file(s) whose pid is no longer
        # a live Copilot (crashed/killed without cleanup). Surfaced so the Picker
        # can offer Reclaim (file-only cleanup) for a worktree with no mux and no
        # live lock -- residue that must be cleared "to the point where the pid
        # lock file is removed". Emitted only when present to keep the dict lean.
        _stale_pids = session_ctx.stale_locks.get(norm) or []
        if _stale_pids:
            d["session_lock_stale"] = True
            d["stale_lock_pids"] = list(_stale_pids)
        # worktree-status-core: the live activity pulse (derived from the
        # agent's assistant.intent stream by the live-pulse extension). Emitted
        # only when present so un-annotated worktrees stay lean; the picker
        # ages it out (dim -> expired) and NEVER reads it as the durable
        # follow_up disposition.
        _intent = session_ctx.live_intent.get(norm)
        if _intent:
            d["live_intent"] = _intent
            _iat = session_ctx.live_intent_at.get(norm)
            if _iat:
                d["live_intent_at"] = _iat
            if session_ctx.live_intent_idle.get(norm):
                d["live_intent_idle"] = True
        # copilot-extensions#228: the graded REST state (busy/idle/
        # awaiting-operator). The crisp value comes from the live-pulse
        # extension's sidecar; when that's absent the backbone fills a coarse
        # busy/idle from a bounded events.jsonl tail -- so live_rest may be
        # present with NO extension loaded (only awaiting-operator is
        # extension-only). Enrichment only; emitted when present.
        _rest = session_ctx.live_rest.get(norm)
        if _rest:
            d["live_rest"] = _rest
            _rat = session_ctx.live_rest_at.get(norm)
            if _rat:
                d["live_rest_at"] = _rat
        # Overall-summary slot: prefer the persisted title (curated by
        # finalize/PR or captured by the status-updater/deregister hook), but
        # fall back to the live session summary so a worktree whose title has
        # not been persisted yet still reads meaningfully instead of
        # "(untitled)".  Mirrors the fallback used by the status/list paths.
        if not (d.get("title") and d["title"] != "null"):
            summary = session_ctx.latest_summary.get(norm)
            if summary:
                d["title"] = summary
    # Direct PR metadata stays distinct from descendant claim projections.
    if rec.prs:
        active = rec.active_pr()
        d["pr"] = pr_ops._pr_to_dict(active) if active is not None else None
        if not current_only:
            d["prs"] = [pr_ops._pr_to_dict(p) for p in rec.prs]
        d["pr_count"] = len(rec.prs)
    else:
        active = None
    active_pr = ({"repo": active.repo, "number": active.number, "state": active.state}
                 if active is not None else None)
    from .worktrees_current_rows import populate_claims
    populate_claims(d, rec, active_pr, current_only=current_only, claim_records=claim_records)
    # #93: mark a worktree hosting a bare (un-muxed) bound Copilot so the picker
    # can annotate its row with an orphan marker (a Copilot the mux fleet view
    # cannot see). Set only when true, to keep the dict lean.
    if bare_orphan_wts and rec.worktree_id in bare_orphan_wts:
        d["session_bare_orphan"] = True
    # #4057/#1416: the cached bound-Copilot liveness hint (reconciled OFF the hot
    # path). Surfaced so the picker's fast (classification-absent) pass can mark a
    # bare-resumed session ACTIVE from cache -- matching what ``_build_active_paths``
    # feeds the git-classify pass. A bare Copilot has no mux, so this is DISTINCT
    # from ``mux_session``; emitted only when fresh+True to keep the dict lean.
    if _fresh_bound_live_hint(rec) is True:
        d["session_bound_live"] = True
    # #4272 bridge-lock: a live bridge-owned Copilot for this worktree (read
    # file-first from its bridge.lock). Surfaced so the fast (classification-
    # absent) pass marks a bare/bridge session ACTIVE from the cheap file read,
    # matching what _build_active_paths feeds the git-classify pass. Set only
    # when true, to keep the dict lean.
    if bridge_live_wts and rec.worktree_id in bridge_live_wts:
        d["session_bridge_live"] = True
    return d


def _execution_leg_payload(
    worktree_id: str,
    binding: tracking.ExecutionLegBinding | None,
    *,
    legacy: bool = False,
) -> dict[str, object]:
    return {
        "worktree_id": worktree_id,
        "execution_leg": binding.to_dict() if binding is not None else None, "legacy": legacy,
    }


def _read_execution_leg_blob(blob_file: str) -> dict[str, Any]:
    if blob_file == "-":
        raw = sys.stdin.read()
    else:
        raw = Path(blob_file).read_text(encoding="utf-8")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("execution-leg blob must be a JSON object")
    return value


def _execution_leg_reservation_path(yaml_path: Path) -> Path:
    return yaml_path.with_suffix(".execution-leg-reservation.json")


def _read_execution_leg_reservation(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ValueError("execution-leg reservation is invalid")
    return value


_EXECUTION_LEG_RESERVATION_DEFAULT_SECONDS = 300
_EXECUTION_LEG_RESERVATION_MAX_SECONDS = 900


def _reservation_timestamp(value: object, *, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise ValueError(f"execution-leg reservation {field} is invalid")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"execution-leg reservation {field} is invalid")
    return parsed.astimezone(timezone.utc)


def _reservation_expired(
    reservation: dict[str, Any],
    *,
    now: datetime,
) -> bool:
    return _reservation_timestamp(
        reservation.get("expires_at"),
        field="expires_at",
    ) <= now


def _reservation_owner_liveness(
    reservation: dict[str, Any],
) -> bool | None:
    _need("locks")
    pid = reservation.get("owner_pid")
    if not isinstance(pid, int) or pid <= 0:
        return None
    if not locks.pid_alive(pid):
        return False
    recorded = reservation.get("owner_start_time")
    if not recorded:
        return True
    current = locks.process_start_time(pid)
    if current is None:
        return True
    return str(current) == str(recorded)


def _write_execution_leg_reservation(
    path: Path,
    value: dict[str, Any],
) -> None:
    _need("secrets")
    temp_path = path.with_name(f"{path.name}.{secrets.token_hex(8)}.tmp")
    try:
        temp_path.write_text(json.dumps(value, separators=(",", ":")), encoding="utf-8",)
        os.replace(temp_path, path)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def _binding_from_payload(value: object) -> tracking.ExecutionLegBinding | None:
    _need("tracking")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("execution-leg reservation contains an invalid binding")
    provider = value.get("provider")
    blob = value.get("blob", {})
    if not isinstance(provider, str) or not provider or not isinstance(blob, dict):
        raise ValueError("execution-leg reservation contains an invalid binding")
    state = str(value.get("state") or "unknown")
    if state not in {"active", "disposed", "unknown"}:
        state = "unknown"
    return tracking.ExecutionLegBinding(
        provider=provider,
        state=state,
        binding_revision=int(value.get("binding_revision") or 0),
        blob=dict(blob),
    )


def cmd_execution_leg(args: argparse.Namespace) -> int:
    """Inspect or mutate a provider-neutral execution-leg binding."""
    _need("cfg", "fin", "secrets", "tracking", "worktree_identity")
    config = cfg.load_config()
    worktree_id = worktree_identity._resolve_worktree_id(args.worktree_id)
    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        return output._json_error(f"Worktree not found: {worktree_id}")

    try:
        if args.action == "get":
            with tracking._RecordLock(yaml_path):
                record = tracking.load_record(yaml_path)
            if record.execution_leg_opaque or record.session_backend_opaque:
                raise ValueError("worktree uses an unsupported hosted-session schema")
            binding = tracking.derive_execution_leg(record)
            output._json_output(
                _execution_leg_payload(
                    worktree_id,
                    binding,
                    legacy=record.execution_leg is None and binding is not None,
                )
            )
            return 0

        if args.action == "clear" and args.if_match_revision is None:
            raise ValueError("execution-leg clear requires --if-match-revision")
        if args.action == "set":
            if not args.provider:
                raise ValueError("execution-leg set requires --provider")
            if args.binding_revision is None or args.binding_revision <= 0:
                raise ValueError("execution-leg set requires a positive --binding-revision")
            if not args.blob_file:
                raise ValueError("execution-leg set requires --blob-file")
        if args.action in {"reserve", "renew"}:
            lease_seconds = getattr(
                args,
                "lease_seconds",
                _EXECUTION_LEG_RESERVATION_DEFAULT_SECONDS,
            )
            if not 1 <= lease_seconds <= _EXECUTION_LEG_RESERVATION_MAX_SECONDS:
                raise ValueError(
                    f"execution-leg {args.action} --lease-seconds must be between "
                    f"1 and {_EXECUTION_LEG_RESERVATION_MAX_SECONDS}"
                )
        if args.action == "reserve":
            if not args.provider:
                raise ValueError("execution-leg reserve requires --provider")
            if getattr(args, "operation", None) not in {"ensure", "dispose"}:
                raise ValueError("execution-leg reserve requires --operation ensure|dispose")
            if not getattr(args, "reservation_owner", None):
                raise ValueError("execution-leg reserve requires --reservation-owner")
        if args.action in {"renew", "release"} and not getattr(
            args, "reservation_token", None
        ):
            raise ValueError(f"execution-leg {args.action} requires --reservation-token")

        mutation_lock = yaml_path.with_suffix(".execution-leg.yaml")
        reservation_path = _execution_leg_reservation_path(yaml_path)
        with tracking._RecordLock(
            mutation_lock,
            timeout=120,
            require_sidecar=True,
        ):
            record = tracking.load_record(yaml_path)
            repo = _repo_for_record(config, record) or config.default_repo
            lifecycle_lock = cast("type[FinalizeLock]", getattr(fin, "FinalizeLock"))(Path(repo.worktree_root) / ".finalize.lock")
            lifecycle_lock.acquire()
            try:
                if not yaml_path.exists():
                    raise ValueError(f"worktree record disappeared: {worktree_id}")
                from .launch_seed_state import execution_leg_mutation
                with execution_leg_mutation(yaml_path, args.action, args.state) as latest:
                    current = tracking.derive_execution_leg(latest)
                    current_revision = (current.binding_revision if current is not None else 0)
                    reservation = (
                        _read_execution_leg_reservation(reservation_path)
                        if reservation_path.exists()
                        else None
                    )
                    if reservation is not None and reservation.get("phase") in {
                        "committing",
                        "releasing",
                    }:
                        result = _binding_from_payload(reservation.get("result_execution_leg"))
                        current_payload = (current.to_dict() if current is not None else None)
                        result_payload = (result.to_dict() if result is not None else None)
                        if current_payload == result_payload:
                            supplied_token = getattr(args, "reservation_token", None)
                            if (
                                args.action in {"set", "clear", "release"}
                                and reservation.get("token") != supplied_token
                            ):
                                raise ValueError("execution-leg reservation token mismatch")
                            reservation_path.unlink()
                            reservation = None
                            if args.action in {"set", "clear", "release"}:
                                output._json_output(_execution_leg_payload(worktree_id, current))
                                return 0
                        elif (int(reservation.get("reserved_revision") or -1) != current_revision):
                            raise ValueError(
                                "execution-leg reservation transition cannot be "
                                "reconciled"
                            )

                    if args.action == "reserve":
                        if reservation is not None:
                            now = datetime.now(timezone.utc)
                            owner_live = _reservation_owner_liveness(reservation)
                            if owner_live is True or (
                                owner_live is None
                                and not _reservation_expired(reservation, now=now)
                            ):
                                owner = str(reservation.get("owner") or "<unknown>")
                                existing_expiry = str(reservation.get("expires_at") or "<unknown>")
                                raise ValueError(
                                    "execution-leg lifecycle operation is already "
                                    f"reserved by {owner} until {existing_expiry}"
                                )
                            previous = _binding_from_payload(
                                reservation.get("previous_execution_leg")
                            )
                            current_payload = (current.to_dict() if current is not None else None)
                            previous_payload = (
                                previous.to_dict() if previous is not None else None
                            )
                            if (
                                reservation.get("phase") == "prepared"
                                and current_payload == previous_payload
                            ):
                                reservation_path.unlink()
                                reservation = None
                            elif (
                                int(reservation.get("reserved_revision") or -1)
                                != current_revision
                            ):
                                raise ValueError(
                                    "expired execution-leg reservation cannot be "
                                    "reconciled because its revision changed"
                                )
                            else:
                                current = previous
                                current_revision = (
                                    current.binding_revision
                                    if current is not None
                                    else max(
                                        0,
                                        int(
                                            reservation.get(
                                                "reserved_revision"
                                            ) or 0
                                        ) - 1,
                                    )
                                )
                        if reservation is not None and (
                            int(reservation.get("reserved_revision") or -1)
                            != current_revision + 1
                        ):
                            raise ValueError(
                                "expired execution-leg reservation cannot be "
                                "reconciled because its revision changed"
                            )
                        if (
                            current is not None
                            and current.state in {"active", "unknown"}
                            and current.provider != args.provider
                        ):
                            raise ValueError(
                                "worktree is already owned by execution-leg "
                                f"provider {current.provider}"
                            )
                        now = datetime.now(timezone.utc)
                        expires_at = now + timedelta(seconds=args.lease_seconds)
                        token = secrets.token_hex(24)
                        previous_value = current.to_dict() if current is not None else None
                        binding = tracking.ExecutionLegBinding(
                            provider=args.provider,
                            state="unknown",
                            binding_revision=(
                                int(reservation.get("reserved_revision") or 0) + 1
                                if reservation is not None
                                else current_revision + 1
                            ),
                            blob=dict(current.blob) if current is not None else {},
                        )
                        reservation_value: dict[str, Any] = {
                            "version": 1,
                            "phase": "prepared",
                            "owner": args.reservation_owner,
                            "owner_pid": getattr(
                                args, "reservation_owner_pid", None
                            ),
                            "owner_start_time": getattr(
                                args, "reservation_owner_start_time", None
                            ),
                            "token": token,
                            "operation": args.operation,
                            "provider": args.provider,
                            "created_at": now.isoformat(timespec="seconds"),
                            "expires_at": expires_at.isoformat(timespec="seconds"),
                            "reserved_revision": binding.binding_revision,
                            "previous_execution_leg": previous_value,
                        }
                        _write_execution_leg_reservation(reservation_path, reservation_value,)
                        latest.execution_leg = binding
                        latest.execution_leg_opaque = False
                        latest.execution_leg_raw = None
                        latest.session_backend = None
                        latest.session_backend_opaque = False
                        latest.session_backend_raw = None
                        tracking._save_record_unlocked(
                            latest,
                            yaml_path,
                            preserve_handoff_reservations=False,
                        )
                        reservation_value["phase"] = "reserved"
                        _write_execution_leg_reservation(reservation_path, reservation_value,)
                        output._json_output({
                            **_execution_leg_payload(worktree_id, binding),
                            "reservation_token": token,
                            "reservation_owner": args.reservation_owner,
                            "created_at": now.isoformat(timespec="seconds"),
                            "expires_at": expires_at.isoformat(timespec="seconds"),
                            "operation": args.operation,
                            "previous_execution_leg": previous_value,
                        })
                        return 0

                    if args.action == "renew":
                        if reservation is None:
                            raise ValueError("execution-leg lifecycle operation is not reserved")
                        if reservation.get("token") != args.reservation_token:
                            raise ValueError("execution-leg reservation token mismatch")
                        if (int(reservation.get("reserved_revision") or -1) != current_revision):
                            raise ValueError("execution-leg reservation revision changed")
                        now = datetime.now(timezone.utc)
                        reservation["expires_at"] = (
                            now + timedelta(seconds=args.lease_seconds)
                        ).isoformat(timespec="seconds")
                        _write_execution_leg_reservation(reservation_path, reservation,)
                        output._json_output({
                            **_execution_leg_payload(worktree_id, current),
                            "reservation_token": args.reservation_token,
                            "expires_at": reservation["expires_at"],
                        })
                        return 0

                    if args.action == "release":
                        if reservation is None:
                            raise ValueError("execution-leg lifecycle operation is not reserved")
                        if reservation.get("token") != getattr(
                            args, "reservation_token", None
                        ):
                            raise ValueError("execution-leg reservation token mismatch")
                        if (int(reservation.get("reserved_revision") or -1) != current_revision):
                            raise ValueError("execution-leg reservation revision changed")
                        binding = _binding_from_payload(reservation.get("previous_execution_leg"))
                        if binding is not None:
                            binding.binding_revision = current_revision + 1
                        latest.execution_leg = binding
                        latest.execution_leg_opaque = False
                        latest.execution_leg_raw = None
                        latest.session_backend = None
                        latest.session_backend_opaque = False
                        latest.session_backend_raw = None
                        reservation["phase"] = "releasing"
                        reservation["result_execution_leg"] = (
                            binding.to_dict() if binding is not None else None
                        )
                        _write_execution_leg_reservation(reservation_path, reservation,)
                        tracking._save_record_unlocked(
                            latest,
                            yaml_path,
                            preserve_handoff_reservations=False,
                        )
                        reservation_path.unlink()
                        output._json_output(_execution_leg_payload(worktree_id, binding))
                        return 0

                    if reservation is not None:
                        supplied_token = getattr(args, "reservation_token", None)
                        if reservation.get("token") != supplied_token:
                            if supplied_token:
                                raise ValueError("execution-leg reservation token mismatch")
                            raise ValueError("execution-leg lifecycle operation is reserved")
                        if (int(reservation.get("reserved_revision") or -1) != current_revision):
                            raise ValueError("execution-leg reservation revision changed")
                    elif getattr(args, "reservation_token", None):
                        raise ValueError("execution-leg lifecycle operation is not reserved")
                    expected = args.if_match_revision
                    if expected is not None and expected != current_revision:
                        raise ValueError(
                            "execution-leg revision mismatch: "
                            f"expected {expected}, found {current_revision}"
                        )
                    if (
                        args.action in {"set", "clear"}
                        and current is not None
                        and current.state in {"active", "unknown"}
                    ):
                        if reservation is None:
                            raise ValueError(
                                "destructive mutation of an active execution leg "
                                "requires its provider-owning reservation"
                            )
                        reservation_provider = reservation.get("provider")
                        if reservation_provider != current.provider:
                            raise ValueError(
                                "execution-leg reservation does not own the "
                                f"current provider {current.provider}"
                            )
                        if args.provider != reservation_provider:
                            raise ValueError(
                                "execution-leg mutation provider must match the "
                                f"owning reservation provider {reservation_provider}"
                            )

                    if args.action == "clear":
                        latest.execution_leg = None
                        latest.execution_leg_opaque = False
                        latest.execution_leg_raw = None
                        latest.session_backend = None
                        latest.session_backend_opaque = False
                        latest.session_backend_raw = None
                        binding = None
                    else:
                        if (
                            latest.status in {"finalizing", "finalized"}
                            and args.state in {"active", "unknown"}
                        ):
                            raise ValueError(
                                "cannot activate an execution leg for a finalizing "
                                "or finalized worktree"
                            )
                        if args.binding_revision <= current_revision:
                            raise ValueError(
                                "execution-leg binding revision must increase: "
                                f"current {current_revision}, requested "
                                f"{args.binding_revision}"
                            )
                        binding = tracking.ExecutionLegBinding(
                            provider=args.provider,
                            state=args.state,
                            binding_revision=args.binding_revision,
                            blob=_read_execution_leg_blob(args.blob_file),
                        )
                        latest.execution_leg = binding
                        latest.execution_leg_opaque = False
                        latest.execution_leg_raw = None
                        latest.session_backend = None
                        latest.session_backend_opaque = False
                        latest.session_backend_raw = None
                    if reservation is not None:
                        reservation["phase"] = "committing"
                        reservation["result_execution_leg"] = (
                            binding.to_dict() if binding is not None else None
                        )
                        _write_execution_leg_reservation(reservation_path, reservation,)
                    tracking._save_record_unlocked(
                        latest,
                        yaml_path,
                        preserve_handoff_reservations=False,
                    )
                    if reservation is not None:
                        reservation_path.unlink()
            finally:
                lifecycle_lock.release()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return output._json_error(str(exc), exit_code=3)

    output._json_output(_execution_leg_payload(worktree_id, binding))
    return 0


def _unsupported_hosted_launch(
    record: tracking.WorktreeRecord | None,
    operation: str,
) -> str:
    """Fail-closed message for launch paths that do not own hosted sessions."""
    if record is not None and _hosted_session_blocks_cleanup(record):
        return (
            f"{operation} cannot launch directly while the worktree has a "
            "live or unknown hosted-session binding"
        )
    return ""


# Worktree-creation core (paired-knowledge carve + _create_worktree_core) is
# componentized into worktree_creation.py -- module-size split,
# module-componentization-discipline effort. Re-exported here so every
# existing caller (resolve_launch_cli.py's/worktree_ops_cli.py's own
# _core()-proxied _create_worktree_core, cmd_execution_leg) and every test's
# monkeypatch.setattr(m, "<name>", ...) keep working exactly as before.
# worktree_creation and launch_environment compatibility re-exports are served lazily via _main_lazy_exports.


def _repo_session_env(config: cfg.Config, work_dir: str = "") -> dict[str, str]:
    """The default repo's ``session_env``, with values templated.

    Values may reference ``{work_dir}``, ``{anchor}``, ``{machine}``,
    ``{repo_name}``, and ``{home}`` -- so a repo can express a per-machine path
    (e.g. ``SUDO_ASKPASS: "{home}/.local/bin/vault-askpass"``) portably. A value
    with an unrecognized placeholder is passed through unchanged rather than
    raising.
    """
    try:
        raw = config.default_repo.session_env
    except Exception:
        return {}
    if not raw:
        return {}
    variables = {
        "work_dir": work_dir,
        "anchor": config.default_repo.anchor,
        "machine": config.machine,
        "repo_name": config.repo_name,
        "home": os.path.expanduser("~"),
    }
    out: dict[str, str] = {}
    for k, v in raw.items():
        try:
            out[k] = v.format(**variables)
        except (KeyError, IndexError, ValueError):
            out[k] = v
    return out


# LaunchPreflight / LaunchPreflightError compatibility re-exports are served lazily via _main_lazy_exports.


def _preflight_launch(
    config: cfg.Config,
    args: argparse.Namespace,
    work_dir: str,
    *,
    allocation_source: str | None = None,
) -> LaunchPreflight:
    """Validate normalized setup state before any launch-side mutation."""
    from .resolve_launch_cli import preflight_launch

    return preflight_launch(config, args, work_dir, allocation_source=allocation_source)


def _launch_preflight_error(
    preflight: LaunchPreflight,
    *,
    json_output: bool = False,
) -> int:
    from .resolve_launch_cli import emit_launch_preflight_error

    return emit_launch_preflight_error(preflight, json_output=json_output)


def _build_launch_cmd(
    config: cfg.Config,
    args: argparse.Namespace,
    work_dir: str,
    profile: cfg.CopilotProfile | None = None,
    *,
    preflight: LaunchPreflight | None = None,
    fallback_copilot_path: str | None = None,
    resume_session: str | None = None,
    session_model: Any = None,
    acp: bool = False,
) -> list[str]:
    """Build the launch command from config or fallback convention.

    If the repo config has ``launch`` / ``launch_recovery`` entries for
    the current platform, those are used with variable substitution.
    Otherwise, in precedence order: a repo ``setup_hook`` or ``copilot_path``
    selects the
    **normalized** launch (the default-setup launcher runs the repo hook, then
    execs Copilot); else a legacy ``tools/setup/setup.{ps1,sh}`` is run as the
    session command; else the plugin's ``default-setup.{ps1,sh}``. A verified
    predecessor executable may be supplied as a final Copilot-path fallback for
    handoff launches only; explicit launch templates, configured
    ``copilot_path``, and legacy setup scripts remain authoritative.
    """
    _need("LaunchPreflightError", "_normalize_bash_forwarding", "apply_process_launcher", "bind_execution_directory", "inst", "native_option_tokens", "platform", "quote_powershell_command", "resolve_launch_pref_flags")
    recovery = getattr(args, "recovery", False)
    repo = config.default_repo
    plat = config.platform  # "windows", "wsl", or "linux"
    plat_key = plat if plat != "wsl" else "linux"
    is_windows = platform.system() == "Windows"
    preflight = preflight or _preflight_launch(config, args, work_dir)
    if preflight.error:
        raise LaunchPreflightError(preflight.error)

    # Try config-driven launch commands first
    launch_map = repo.launch_recovery if recovery else repo.launch
    if plat_key in launch_map:
        template = launch_map[plat_key]
        anchor = repo.anchor
        variables = {
            "work_dir": work_dir,
            "anchor": anchor,
            "machine": config.machine,
            "repo_name": config.repo_name,
            "home": os.path.expanduser("~"),
        }
        cmd = [arg.format(**variables) for arg in template]
    else:
        # No config-driven launch template. Three sub-cases, in precedence:
        #   1. NORMALIZED: repo declares a setup_hook -> the default-setup
        #      launcher runs the hook (context by arg, not env), then execs
        #      Copilot. This inverts the legacy setup.ps1-as-launch flow.
        #   2. LEGACY: repo ships tools/setup/setup.{ps1,sh} -> run it as the
        #      session command (it execs Copilot itself). Unchanged behavior.
        #   3. DEFAULT: neither -> the plugin's default-setup launcher.
        # Resolve from the anchor repo so a worktree pinned to an older commit
        # still picks up the latest setup script (anchor is fetched pre-launch).
        anchor = repo.anchor
        variables = {
            "work_dir": work_dir,
            "anchor": anchor,
            "machine": config.machine,
            "repo_name": config.repo_name,
            "home": os.path.expanduser("~"),
        }
        session_dirs = [d.format(**variables) for d in repo.session_path.get(plat_key, [])]
        session_path_arg = os.pathsep.join(session_dirs) if session_dirs else ""
        hook_path = repo.setup_hook.get(plat_key)
        # env_script: resolve like setup_hook, but its captured environment is
        # applied to the Copilot exec (see RepoConfig.env_script). Present ->
        # force the normalized default-setup launcher (never legacy) so
        # -EnvScript / --env-script is honored.
        env_script_path = repo.env_script.get(plat_key)
        resolved_env_script = ""
        if env_script_path:
            resolved_env_script = env_script_path.format(**variables)
            if not os.path.isabs(resolved_env_script):
                resolved_env_script = str(Path(anchor) / resolved_env_script)
        copilot_path = repo.copilot_path.get(plat_key)
        configured_copilot_path = copilot_path.format(**variables) if copilot_path else ""
        resolved_copilot_path = configured_copilot_path or fallback_copilot_path or ""
        if hook_path:
            # (1) Normalized launch via the default-setup launcher + repo hook.
            resolved_hook = hook_path.format(**variables)
            if not os.path.isabs(resolved_hook):
                resolved_hook = str(Path(anchor) / resolved_hook)
            config_root_path = preflight.config_root_path
            if is_windows:
                launcher = str(inst.scripts_dir() / "default-setup.ps1")
                cmd = [
                    "pwsh.exe",
                    "-NoProfile",
                    "-NoLogo",
                    "-File",
                    launcher,
                    "-Machine",
                    config.machine,
                    "-SetupHook",
                    resolved_hook,
                ]
                if config_root_path:
                    cmd += ["-ConfigRoot", config_root_path, "-RuntimePython", sys.executable]
                if session_path_arg:
                    cmd += ["-SessionPath", session_path_arg]
                if resolved_env_script:
                    cmd += ["-EnvScript", resolved_env_script]
                if resolved_copilot_path:
                    cmd += ["-CopilotPath", resolved_copilot_path]
                if recovery:
                    cmd.append("-Recovery")
            else:
                launcher = str(inst.scripts_dir() / "default-setup.sh")
                cmd = [
                    "bash",
                    launcher,
                    "--machine",
                    config.machine,
                    "--setup-hook",
                    resolved_hook,
                ]
                if config_root_path:
                    cmd += ["--config-root", config_root_path, "--runtime-python", sys.executable]
                if session_path_arg:
                    cmd += ["--session-path", session_path_arg]
                if resolved_env_script:
                    cmd += ["--env-script", resolved_env_script]
                if resolved_copilot_path:
                    cmd += ["--copilot-path", resolved_copilot_path]
                if recovery:
                    cmd.append("--recovery")
        elif is_windows:
            setup_path = str(Path(anchor) / "tools" / "setup" / "setup.ps1")
            legacy = (
                Path(setup_path).is_file()
                and not resolved_env_script
                and not configured_copilot_path
            )
            if not legacy:
                setup_path = str(inst.scripts_dir() / "default-setup.ps1")
            cmd = [
                "pwsh.exe",
                "-NoProfile",
                "-NoLogo",
                "-File",
                setup_path,
                "-Machine",
                config.machine,
            ]
            # session_path is only understood by the default-setup launcher;
            # never pass it to a legacy setup.ps1 (unknown params would leak
            # through to Copilot as bogus args).
            if session_path_arg and not legacy:
                cmd += ["-SessionPath", session_path_arg]
            if resolved_env_script:
                cmd += ["-EnvScript", resolved_env_script]
            if resolved_copilot_path and not legacy:
                cmd += ["-CopilotPath", resolved_copilot_path]
            if recovery:
                cmd.append("-Recovery")
        else:
            setup_path = str(Path(anchor) / "tools" / "setup" / "setup.sh")
            legacy = (
                Path(setup_path).is_file()
                and not resolved_env_script
                and not configured_copilot_path
            )
            if not legacy:
                setup_path = str(inst.scripts_dir() / "default-setup.sh")
            cmd = ["bash", setup_path, "--machine", config.machine]
            if session_path_arg and not legacy:
                cmd += ["--session-path", session_path_arg]
            if resolved_env_script:
                cmd += ["--env-script", resolved_env_script]
            if resolved_copilot_path and not legacy:
                cmd += ["--copilot-path", resolved_copilot_path]
            if recovery:
                cmd.append("--recovery")

    passthrough_start = len(cmd)
    extra = getattr(args, "copilot_args", []) or []
    cmd.extend(extra)

    # Append profile-specific Copilot args
    profile_args = profile.copilot_args if profile and profile.copilot_args else []
    cmd.extend(profile_args)
    generated = []
    native_options = native_option_tokens(cmd, passthrough_start=passthrough_start)

    # Auto-approve non-ACP sessions (--allow-all) and force --experimental so
    # SDK extensions load. `is_acp` detects embedded `--acp` (keeping directory
    # binding & PowerShell envelope packing when Bridge appends `--acp` later);
    # `acp_launch` also covers producer-side ACP intent (`acp`, `--bridge`,
    # `--native-resume-session`).
    is_acp = "--acp" in native_options
    acp_launch = (
        is_acp
        or acp
        or bool(getattr(args, "native_resume_session", None))
        or (bool(getattr(args, "bridge", False)) and bool(getattr(args, "json", False)))
    )
    if not acp_launch and not any(
        flag in native_options for flag in ("--allow-all-tools", "--allow-all", "--yolo")
    ):
        generated.append("--allow-all")
    if "--experimental" not in native_options:
        generated.append("--experimental")

    # Re-express persisted settings.json preferences without overriding explicit
    # flags. For ACP sessions, suppress `--model`/`--reasoning-effort`/`--fusion-tier`
    # (`--fusion-tier` fails under `--acp`; Bridge carries model/effort over ACP).
    if not is_acp:
        resuming = bool(resume_session) or any(
            flag in native_options for flag in ("--resume", "-r", "--continue")
        )
        from .session_model_state import native_option_args
        generated.extend(resolve_launch_pref_flags(
            native_option_args(cmd, passthrough_start=passthrough_start),
            resuming=resuming, resume_session=resume_session, persisted_selection=session_model,
            **({"acp": True} if acp_launch else {}),
        ))
        cmd = bind_execution_directory(cmd, work_dir, LaunchPreflightError,
            passthrough_start=passthrough_start, native_suffix=generated)
    else:
        cmd = [*_normalize_bash_forwarding(cmd, passthrough_start), *generated]

    # Every resolved session command passes through one installed wrapper.
    # This gives optional sibling integrations a single pre-exec seam even for
    # explicit and legacy launch templates, while recovery remains available.
    if is_windows:
        wrapper = str(inst.scripts_dir() / "launch-command.ps1")
        prefix = ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", wrapper]
    else:
        wrapper = str(inst.scripts_dir() / "launch-command.sh")
        prefix = ["bash", wrapper]
    if recovery:
        prefix.append("--recovery")
    prefix.append("--")
    cmd = apply_process_launcher(cmd, args, LaunchPreflightError)
    return prefix + (cmd if is_acp else quote_powershell_command(cmd, LaunchPreflightError))


def _emit_parent_context_hint(record: tracking.WorktreeRecord, *, to_stderr: bool = False) -> None:
    """Surface a worktree's originating ``parent_session`` as a *hint* only.

    A worktree with no session of its own used to auto-resume its
    ``parent_session`` (#1029). But that session belongs to a *different*
    worktree, and Copilot's resume-auto-cd adopts the resumed session's
    persisted cwd -- so the tab (named after THIS worktree's id) would open in
    the parent's directory, mismatching the mux worktree id and the loaded
    path. Fix B keeps the pointer as context only: the operator can ``/resume``
    it explicitly once inside, preserving path/mux alignment.

    ``to_stderr`` routes the hint to stderr for the JSON-emitting launch path
    (a stdout write there would corrupt the JSON contract).
    """
    _need("sessions")
    parent = sessions.validate_session_id(record.parent_session)
    if not parent:
        return
    msg = (
        f"   No session of its own -- originating context is {parent[:12]} "
        f"(run /resume {parent[:8]} inside to load it here)."
    )
    if to_stderr:
        sys.stderr.write(msg + "\n")
    else:
        print(msg)


# Handoff-cutover choreography (spawn/retry/retire result builders, the
# Stage 13 completion race) is componentized into handoff_cutover.py --
# module-size split, module-componentization-discipline effort. Re-exported
# here so every existing caller (handoff_cli.py's proxies, the resident
# monitor's _monitor_retire_handoff_predecessor/_monitor_trigger_handoff_cutover)
# and every test's monkeypatch.setattr(m, "<name>", ...) keep working exactly
# as before.
# handoff_cutover compatibility re-exports are served lazily via _main_lazy_exports.


def cmd_resolve(args: argparse.Namespace) -> int:
    """Resolve a launch plan and emit it as JSON."""
    return resolve_cli.cmd_resolve(args)

# resolve launch helpers are componentized into resolve_cli.py,
# resolve_launch_cli.py, resolve_machine_cli.py, resolve_picker_cli.py, and resolve_system_cli.py.

# worktree_identity compatibility re-exports are served lazily via _main_lazy_exports.

# ═══════════════════════════════════════════════════════════════════════════
# post-exit -- finalization after Copilot exits
# ═══════════════════════════════════════════════════════════════════════════


def _sweep_orphans_on_exit() -> None:
    """Best-effort idle-gated orphan-mux sweep at the *session-end* boundary
    (#713/#2149).

    agent-worktrees runs **no persistent monitor process**. Orphaned mux+Copilot
    sessions of finalized/gone worktrees are reaped on a cadence at the two
    natural lifecycle boundaries instead: on picker *launch* (the sweep in
    :func:`_run_new_picker`) and here, when a session *ends*. Both reuse the same
    idle-gated predicate in :func:`reap_orphan_mux_sessions` -- an attached,
    system-owned, still-active, or recently-busy session is always spared, so a
    worktree finalized-from-inside while its Copilot is still working is never
    killed. This closes the "reaped only when you next open the picker" gap
    without a daemon or scheduled task. Never raises.
    """
    try:
        payload = reap_orphan_mux_sessions()
        reaped = payload.get("reaped") or []
        if reaped:
            output.ok(f"Reaped {len(reaped)} idle orphan mux session(s): {', '.join(reaped)}")
    except Exception:
        pass
    _sweep_managed_on_exit()
    _sweep_launcher_shells_on_exit()
    _sweep_finished_sessions_on_cadence()


def _sweep_finished_sessions_on_cadence() -> None:
    """Best-effort auto-clean of FINISHED session worktrees at a lifecycle
    boundary (the no-daemon prune-on-next-start cadence).

    Extends the same picker-launch + session-end cadence as the mux/managed/
    launcher sweeps to the ordinary (non-managed) worktrees the manual
    ``cleanup`` would remove -- ``finalized`` / merged / git-COMPLETED ones idle
    past the grace window -- so finished user worktrees self-heal without a
    background service (the ~hundreds-of-stale-worktrees accumulation). Reuses
    :func:`sweep_finished_session_worktrees`, which mirrors the manual cleanup's
    conservative safety exactly. Gated by the :func:`auto_clean_enabled`
    kill-switch and wrapped best-effort; never raises.
    """
    # Stage D: reap_cli is cluster-free; resolve via _self_override.
    from . import reap_cli as _reap_cli

    auto_clean_enabled = _self_override("auto_clean_enabled", _reap_cli.auto_clean_enabled)
    sweep_finished_session_worktrees = _self_override("sweep_finished_session_worktrees", _reap_cli.sweep_finished_session_worktrees)

    if not auto_clean_enabled():
        return
    try:
        report = sweep_finished_session_worktrees()
        removed = report.get("removed") or []
        if removed:
            output.ok(f"Auto-cleaned {len(removed)} finished worktree(s).")
    except Exception:
        pass


def _write_session_lifecycle_receipt(payload: dict[str, Any], state: str) -> None:
    # Stage D: status_monitor_runtime is cluster-free.
    from . import status_monitor_runtime as _smr

    version, _environment = _session_lifecycle_metadata(payload)
    launch_key = _session_lifecycle_launch_key(payload, version)
    if not launch_key:
        return
    root = _self_override("_aw_runtime_home", _smr._aw_runtime_home)() / ".session-context"
    target = root / f"lifecycle-{launch_key}.json"
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        root.mkdir(parents=True, exist_ok=True)
        prune_before = time.time() - 60 * 60
        for candidate in root.glob("lifecycle-*.json"):
            try:
                if candidate.stat().st_mtime < prune_before:
                    candidate.unlink()
            except OSError:
                pass
        temporary.write_text(
            json.dumps(
                {"launchKey": launch_key, "state": state},
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        os.replace(temporary, target)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def _sweep_managed_on_exit() -> None:
    """Best-effort GC of leaked system/bridge worktrees at a lifecycle boundary.

    Same **no-daemon** cadence as the mux reap: the conservative managed sweep
    (:func:`sweep_managed_worktrees` -- provably-dead only: FINAL/UNUSED, no
    active process, no follow-up, idle past grace) runs on picker *launch* and
    session *end*, so leaked ``system``/``bridge`` worktrees don't accumulate
    without any scheduled task or monitor process (#1069). A caller worktree's
    session ending is exactly when its bridge worktree becomes reapable, so this
    boundary is where the accumulation is caught. Never raises.
    """
    # Stage D: sweep_managed_worktrees is owned by reap_cli.
    from . import reap_cli as _reap_cli

    try:
        report = _self_override("sweep_managed_worktrees", _reap_cli.sweep_managed_worktrees)()
        removed = report.get("removed") or []
        if removed:
            output.ok(
                f"GC'd {len(removed)} leaked managed worktree(s): "
                + ", ".join(x["id"] for x in removed)
            )
    except Exception:
        pass


def _sweep_launcher_shells_on_exit() -> None:
    """Best-effort reap of orphaned launcher shells on the no-daemon cadence.

    Runs the same conservative, positive-signature predicate as the
    ``reap-shells`` command (parent-exited + idle, with service/self/live-
    descendant safety), killing for real. Shares the picker-launch + session-end
    cadence with the mux and managed sweeps so pwsh/python launcher scaffolding
    stranded by a force-closed terminal doesn't accumulate without a daemon
    (copilot-extensions #102). The ending session's own tree is always spared
    (self-preservation), and a live session's launcher is spared while its
    terminal (its parent) is alive. Never raises.
    """
    # Stage D: reap_orphan_launcher_shells is owned by reap_cli.
    from . import reap_cli as _reap_cli

    try:
        payload = _self_override("reap_orphan_launcher_shells", _reap_cli.reap_orphan_launcher_shells)(dry_run=False)
        reaped = payload.get("reaped") or []
        if reaped:
            output.ok(
                f"Reaped {len(reaped)} orphaned launcher shell(s): "
                + ", ".join(str(p) for p in reaped)
            )
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
# status
# ═══════════════════════════════════════════════════════════════════════════


def _cmd_status_write(
    args: argparse.Namespace,
    *,
    summary: str | None,
    title: str | None = None,
    activity: str | None = None,
    follow_up: bool | None = None,
    paused: bool | None = None,
) -> int:
    """Write mode of `status`: annotate THIS worktree's agent-asserted
    disposition (summary / title / activity / follow-up / paused). Resolves
    the worktree from CWD (or --worktree-id). Orthogonal to git/session
    state; see the worktree-status-core effort and the agent-fabric vision
    (disposition-is-asserted-pulse-is-derived).
    """
    _need("cfg", "codename_tracking", "tracking", "worktree_identity")
    try:
        tracking.normalize_asserted_title(title)
    except ValueError as error:
        output.err(str(error))
        return 1
    config = cfg.load_config()
    worktree_id = worktree_identity._infer_worktree_id(getattr(args, "worktree_id", None), config)
    if not worktree_id:
        output.err(
            "Could not determine worktree ID. Run from inside a worktree or pass --worktree-id."
        )
        return 1
    worktree_id = worktree_identity._resolve_worktree_id(worktree_id)
    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        output.err(f"Tracking file not found at {yaml_path}. Cannot annotate an unknown worktree.")
        return 1
    # Backfill codenames before the disposition RMW: the allocation and
    # per-record locks must not nest in opposite order.
    peek = tracking.load_record(yaml_path)
    # Republish the effective agenda policy for the post-tool reminder hooks,
    # so a running session picks up an `agendas.default` change on its next
    # disposition write rather than only at session start/resume.
    try:
        from . import session_context as _session_context

        _session_context.publish_agenda_policy(config, peek)
    except Exception:
        pass
    if not peek.codename:
        try:
            codename_tracking.ensure_codename(
                peek, cfg.tracking_dir(), codename_tracking.wordlist_for_repo(config),
                **codename_tracking.allocation_policy_kwargs_for_repo(config),
            )
        except codename_tracking.CodenameAttributionPolicyError as e:
            # Round-5 review finding: this backfill can raise a policy
            # rejection -- report it cleanly instead of a raw traceback
            # (this command has no --json envelope of its own to
            # preserve, but a plain traceback is still a defect).
            output.err(str(e))
            return 1
    # Dispatch the whole locked transaction, with the same-code pre-send fallback.
    session_id = os.environ.get("COPILOT_AGENT_SESSION_ID") or None
    # Resolved here (mirrors session_id): the status_reported durable trace
    # must use THIS project, never a resident daemon's own ambient one.
    try:
        project = cfg.project_name()
    except Exception:
        project = None
    from . import locks as _locks
    from . import status_monitor_runtime as _smr
    from . import tracking_write

    _monitor_lock_path = _self_override("_monitor_lock_path", _smr._monitor_lock_path)
    _ensure_status_monitor = _self_override("_ensure_status_monitor", _smr._ensure_status_monitor)
    _status_monitor_enabled = _self_override(
        "_status_monitor_enabled", _smr._status_monitor_enabled
    )
    try:
        result = tracking_write.dispatch(
            "status_disposition_write",
            {
                "worktree_id": worktree_id,
                "yaml_path": str(yaml_path),
                "summary": summary,
                "title": title,
                "retain_full_title": title is not None,
                "activity": activity,
                "follow_up": follow_up,
                "paused": paused,
                "session_id": session_id,
                "project": project,
            },
            read_lock_data=lambda: _locks.read_lock(_monitor_lock_path()),
            ensure_monitor=_ensure_status_monitor if _status_monitor_enabled() else None,
            min_version=4 if follow_up is True else 3,  # v4 invalidates child-finalization proofs on reopen.
        )
    except tracking_write.ResidentRecoveryHeld as e: return tracking_write.refuse_recovery(e, json_output=getattr(args, "json", False))
    except tracking_write.AmbiguousWriteOutcome as e:
        output.err(f"Disposition write to worktree {worktree_id} is in an unknown state: {e}")
        return 1
    if result.get("error") == "invalid_title":
        output.err(result["detail"])
        return 1
    if result.get("error") == "terminal_managed":
        output.err(
            f"Worktree {worktree_id} is terminal and managed; refusing disposition changes."
        )
        return 1
    if result.get("error") == "effort_bound":
        output.err(
            "Cannot resolve this worktree while an effort remains bound. "
            "Complete, transfer, or replace it with 'effort-focus'."
        )
        return 1
    flag = "follow-ups pending" if result["follow_up"] else "resolved"
    msg = f"[OK] Worktree {worktree_id[-4:]} disposition: {flag}"
    if result.get("paused"):
        msg += " (paused)"
    elif paused is False:
        msg += " (unpaused)"  # explicit clear confirmation, not just silence
    if title is not None and result["title"]:
        msg += f" -- title: {result['title']}"
    if activity is not None and result.get("activity"):
        msg += f" -- activity: {result['activity']}"
    if result["summary"]:
        msg += f" -- {result['summary']}"
    print(msg)
    return 0


def _cmd_status_history(args: argparse.Namespace) -> int:
    """Read mode of `status --history`: print THIS worktree's durable disposition
    trajectory (summary / title / follow-up over time), newest last. Resolves the
    worktree from CWD (or --worktree-id). Honors --json / --limit."""
    _need("cfg", "disposition_history", "worktree_identity")
    config = cfg.load_config()
    worktree_id = worktree_identity._infer_worktree_id(getattr(args, "worktree_id", None), config)
    if not worktree_id:
        output.err(
            "Could not determine worktree ID. Run from inside a worktree or pass --worktree-id."
        )
        return 1
    worktree_id = worktree_identity._resolve_worktree_id(worktree_id)
    limit = getattr(args, "limit", None)
    entries = disposition_history.read(worktree_id, limit=limit)
    if getattr(args, "json", False):
        output._json_output({"worktree_id": worktree_id, "history": entries})
        return 0
    if not entries:
        print(f"No disposition history for {worktree_id[-4:]}.")
        return 0
    print(
        f"Disposition history for {worktree_id[-4:]} "
        f"({len(entries)} entr{'y' if len(entries) == 1 else 'ies'}):"
    )
    for e in entries:
        at = e.get("at") or "?"
        changed = ",".join(e.get("changed") or []) or "-"
        flag = "!" if e.get("follow_up") else " "
        pause_flag = "\u23f8" if e.get("paused") else " "  # disambiguates (un)pausing
        kind = e.get("kind") or "status"
        sess = e.get("session")
        sess_tag = f" {sess[-6:]}" if isinstance(sess, str) and sess else ""
        title = e.get("title")
        summary = e.get("summary") or ""
        head = f"  {at} [{flag}{pause_flag}] {kind}{sess_tag} ({changed})"
        if title:
            head += f" title: {title}"
        print(head)
        if summary:
            print(f"        {summary}")
    return 0


# session/history/effort metadata surfaces are componentized into session_metadata_cli.py.


# status-family subcommand surfaces are componentized into status_cli.py,
# status_bar_cli.py, status_updater_cli.py, and status_monitor_runtime.py.

# status-updater / status-monitor runtime helpers moved to status_updater_cli.py
# and status_monitor_runtime.py.

_RETIRE_TERMINAL_FAILURE_METHODS = frozenset(
    {
        "process-identity-unavailable",
        "process-identity-mismatch",
        "identity-mismatch-skip",
        "identity-unresolved-skip",
        "last-window-skip",
    }
)
_RETIRE_ABANDON_GRACE_S = 600

def _pending_handoff_retire_requests(
    record: tracking.WorktreeRecord,
) -> list[dict[str, Any]]:
    """Every consumed/associated handoff whose predecessor still needs
    retirement, oldest first -- the shared core both
    :func:`_monitor_pending_handoff_predecessor_retire` (the daemon's
    one-at-a-time sweep) and ``handoffs-check`` (which retires every stale
    predecessor on a worktree in one pass, not just the first) build on.

    Considers every non-``cancelled`` handoff on the record (``pending`` --
    a candidate is associated but not yet linked -- and ``linked``, i.e.
    fully confirmed), not just ``record.pending_handoffs``. A handoff
    reaches ``linked`` well before its predecessor is actually retired (that
    is a separate, later step), so restricting this to the still-``pending``
    subset made a predecessor whose retire failed hours ago -- the daemon's
    own sweep had already long since moved past that handoff to newer ones
    -- permanently invisible to both the automatic sweep and this on-demand
    check, even though the mux pane was still sitting there alive.

    A token whose retire attempts are ALL unrecoverable-class failures
    (`_RETIRE_TERMINAL_FAILURE_METHODS`) for at least
    `_RETIRE_ABANDON_GRACE_S` is concluded ("abandoned") rather than
    surfaced again -- see the abandonment pass below. Before this fix, no
    terminal condition existed at all: a predecessor whose own process had
    already exited (so identity could never be proven again) was retried
    every sweep forever, confirmed in production as thousands of no-op
    retries spanning days across several worktrees.
    """
    _need("activity", "cfg", "handoff_trace", "sessions")
    worktree_id = getattr(record, "worktree_id", None)
    if not worktree_id:
        return []
    candidates = [
        h for h in (getattr(record, "handoffs", None) or ())
        if getattr(h, "state", None) != "cancelled"
        and str(getattr(h, "token", "") or "").strip()
        and str(getattr(h, "successor", None) or getattr(h, "candidate", None) or "").strip()
    ]
    if not candidates:
        return []
    # Merge durable handoff_trace with rolling activity.jsonl (64-event cap).
    trace_events: list[dict[str, Any]] = []
    project = cfg.active_project()
    if project:
        try:
            trace_events = handoff_trace.read_trace(project, worktree_id)
        except Exception:
            trace_events = []
    spawn_events = [e for e in trace_events if e.get("event") == "handoff_cutover_spawn"]
    spawn_events += activity.read_events(
        worktree_id=worktree_id, event="handoff_cutover_spawn", limit=64,
    )
    spawned = {
        str(event.get("handoff_token") or "").strip(): event
        for event in spawn_events
        if str(event.get("handoff_token") or "").strip()
    }
    retire_events = [e for e in trace_events if e.get("event") == "handoff_predecessor_retire"]
    retire_events += activity.read_events(
        worktree_id=worktree_id, event="handoff_predecessor_retire", limit=64,
    )
    retired = {
        str(event.get("handoff_token") or "").strip()
        for event in retire_events
        # A genuinely successful retirement ("gone") or a confirmed-
        # unrecoverable one ("abandoned", see below) both count as
        # "handled" -- matching Stage 13's own success gate (see
        # _maybe_emit_stage_13). A merely-failed attempt (e.g.
        # "left-running" on a stale/incorrect identity hint) must stay
        # retryable, not be permanently abandoned on its own.
        if event.get("outcome") in ("gone", "abandoned")
        and str(event.get("handoff_token") or "").strip()
    }
    # A predecessor whose retire attempts have ALL failed the same
    # unrecoverable way for a sustained period is never coming back --
    # most commonly because the predecessor's own Copilot process already
    # exited on its own days ago, so mux_binding_for_session can never find
    # a live lock to prove identity against again. Retrying that forever
    # (previously: no terminal condition existed at all) wastes every sweep
    # indefinitely and leaves a stale request permanently contesting a pane
    # a much later, unrelated session has since legitimately reused --
    # confirmed in production as thousands of no-op retries across several
    # worktrees, one running 3+ days straight. `_RETIRE_TERMINAL_FAILURE_
    # METHODS` are the outcomes that can never self-resolve by "the
    # predecessor eventually starts responding" (unlike a fresh
    # process-identity check racing a just-spawned successor); a token
    # failing only with those, for at least `_RETIRE_ABANDON_GRACE_S`,
    # is concluded rather than retried again. The conclusion is logged
    # exactly once (that log event is itself what the `retired` set above
    # picks up on the next sweep, self-limiting without extra state).
    by_token: dict[str, list[dict[str, Any]]] = {}
    for event in retire_events:
        token = str(event.get("handoff_token") or "").strip()
        if token:
            by_token.setdefault(token, []).append(event)
    now_ts = time.time()
    for token, events in by_token.items():
        if token in retired:
            continue
        if not events or not all(
            e.get("method") in _RETIRE_TERMINAL_FAILURE_METHODS for e in events
        ):
            continue
        failure_times = []
        for event in events:
            try:
                failure_times.append(
                    datetime.fromisoformat(
                        str(event.get("ts")).replace("Z", "+00:00")
                    ).timestamp()
                )
            except (TypeError, ValueError):
                continue
        if not failure_times or (now_ts - min(failure_times)) < _RETIRE_ABANDON_GRACE_S:
            continue
        last = events[-1]
        activity.log_event(
            "handoff_predecessor_retire",
            worktree_id=worktree_id,
            session_id=last.get("session_id"),
            source="python",
            handoff_token=token,
            old_pane=last.get("old_pane"),
            successor_verified=True,
            reason="monitor-abandoned",
            method=last.get("method"),
            outcome="abandoned",
            copilot_found=0,
            copilot_reaped=0,
            copilot_survivors=0,
        )
        retired.add(token)
    requests: list[dict[str, Any]] = []
    for handoff in reversed(sorted(candidates, key=lambda h: getattr(h, "ordinal", 0))):
        token = str(getattr(handoff, "token", "") or "").strip()
        if token in retired:
            continue
        successor_session = str(
            getattr(handoff, "successor", None) or getattr(handoff, "candidate", None) or ""
        ).strip()
        spawn = spawned.get(token)
        if not spawn:
            continue
        predecessor_session = str(
            spawn.get("session_id") or getattr(handoff, "predecessor", "") or ""
        ).strip()
        old_pane = str(spawn.get("old_pane") or "").strip() or None
        if not predecessor_session or not old_pane:
            continue
        predecessor_pid = spawn.get("predecessor_copilot_pid")
        try:
            predecessor_pid = (
                int(str(predecessor_pid).strip()) if predecessor_pid not in (None, "") else None
            )
        except (TypeError, ValueError):
            predecessor_pid = None
        predecessor_start = str(spawn.get("predecessor_copilot_start_time") or "").strip() or None
        # The recorded predecessor_copilot_pid/start_time can itself be
        # permanently wrong for a handoff whose spawn event predates the
        # process-identity fix (context-handoff previously logged its own
        # Node extension-host pid, not the actual copilot process) -- no
        # future fix corrects data already written. A fresh, session-scoped
        # mux_binding_for_session() lookup is the same stronger identity
        # proof the spawn-time fix now trusts; prefer it here too so a
        # historically-poisoned old_pane/pid pairing can still be resolved
        # and retired instead of permanently failing its identity check.
        try:
            live_binding = sessions.mux_binding_for_session(
                predecessor_session,
                expected_session_name=sessions.mux_session_name(worktree_id),
            )
        except Exception:
            live_binding = None
        if live_binding:
            old_pane = live_binding.get("pane_id") or old_pane
            predecessor_pid = live_binding.get("copilot_pid")
            predecessor_start = str(live_binding.get("copilot_start_time") or "").strip() or None
        yield_reason = "linked" if getattr(handoff, "successor", None) else "candidate"
        requests.append({
            "handoff_token": token,
            "worktree_id": worktree_id,
            "predecessor_session_id": predecessor_session,
            "predecessor_pid": predecessor_pid,
            "predecessor_start_time": predecessor_start,
            "retire_pane": old_pane,
            "mux_session": str(spawn.get("expected_mux_session") or "").strip() or None,
            "successor_session_id": successor_session,
            "retire_reason": f"monitor-successor-{yield_reason}",
        })
    return requests


def _monitor_pending_handoff_predecessor_retire(
    record: tracking.WorktreeRecord,
    *,
    require_monitor_enabled: bool = True,
) -> dict[str, Any] | None:
    """Return the oldest associated handoff awaiting predecessor retirement.

    Explicit diagnostics pass ``require_monitor_enabled=False`` to bypass
    the automatic sweep's test-only monitor-disable gate.
    """
    # Stage D: status_monitor_runtime is cluster-free.
    from . import status_monitor_runtime as _smr

    if require_monitor_enabled and not _self_override("_status_monitor_enabled", _smr._status_monitor_enabled)():
        return None
    requests = _pending_handoff_retire_requests(record)
    return requests[0] if requests else None


def _monitor_retire_handoff_predecessor(
    request: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Invoke the existing handoff-cutover retire choreography in-process."""
    _need("_handoff_cutover_retire_result", "activity", "sessions")
    binding = None
    predecessor_session = str(request.get("predecessor_session_id") or "").strip() or None
    if predecessor_session:
        worktree_id = str(request.get("worktree_id") or "").strip() or None
        expected_session_name = sessions.mux_session_name(worktree_id) if worktree_id else None
        try:
            binding = sessions.mux_binding_for_session(
                predecessor_session, expected_session_name=expected_session_name
            )
        except TypeError:
            try:
                binding = sessions.mux_binding_for_session(predecessor_session)
            except Exception:
                binding = None
        except Exception:
            binding = None
    predecessor_pid = request.get("predecessor_pid")
    predecessor_start = request.get("predecessor_start_time")
    if binding:
        current_pid = binding.get("copilot_pid")
        current_start = str(binding.get("copilot_start_time") or "").strip() or None
        if (
            predecessor_pid is not None
            and current_pid != predecessor_pid
            or predecessor_start not in (None, "")
            and current_start != str(predecessor_start)
        ):
            activity.log_event(
                "handoff_predecessor_retire",
                worktree_id=request.get("worktree_id"),
                session_id=predecessor_session,
                source="python",
                handoff_token=request.get("handoff_token"),
                successor_session_id=request.get("successor_session_id"),
                old_pane=request.get("retire_pane"),
                successor_verified=True,
                reason=request.get("retire_reason"),
                method="process-identity-mismatch",
                outcome="identity-mismatch",
                copilot_found=0,
                copilot_reaped=0,
                copilot_survivors=0,
            )
            return 1, {
                "ok": False,
                "pane": request.get("retire_pane"),
                "gone": False,
                "method": "process-identity-mismatch",
                "expected_copilot_pid": predecessor_pid,
                "expected_copilot_start_time": predecessor_start,
            }
    return _handoff_cutover_retire_result(
        argparse.Namespace(
            worktree_id=request.get("worktree_id"),
            session_id=predecessor_session,
            handoff_token=request.get("handoff_token"),
            mux_session=request.get("mux_session"),
            require_mux_identity=bool(request.get("mux_session")),
            retire_pane=request.get("retire_pane"),
            successor_verified=True,
            retire_reason=request.get("retire_reason"),
            successor_session_id=request.get("successor_session_id"),
            expected_copilot_pid=predecessor_pid,
            expected_copilot_start_time=predecessor_start,
            seed=None,
            dry_run=False,
            json=True,
        )
    )


def _monitor_trigger_handoff_cutover(
    request: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    """Invoke the existing handoff-cutover spawn choreography in-process."""
    _need("_handoff_cutover_spawn_result", "sessions")
    predecessor_session = str(request.get("predecessor_session_id") or "").strip() or None
    predecessor_pid = request.get("predecessor_pid")
    predecessor_start = request.get("predecessor_start_time")
    old_pane = None
    mux_session = None
    if predecessor_session:
        worktree_id = str(request.get("worktree_id") or "").strip() or None
        expected_session_name = sessions.mux_session_name(worktree_id) if worktree_id else None
        try:
            binding = sessions.mux_binding_for_session(
                predecessor_session, expected_session_name=expected_session_name,
            )
        except Exception:
            binding = None
        if binding:
            # Trust a freshly resolved, session-scoped binding unconditionally --
            # it is keyed off the predecessor's own registered ``inuse.<pid>.lock``
            # (a strong per-session identity proof), whereas ``predecessor_pid``
            # here is only ever a caller-supplied *hint* (e.g. context-handoff's
            # own `handoff_requested` activity field, which historically recorded
            # its own Node extension-host pid rather than the actual `copilot`
            # process -- #handoff-cutover-lifecycle-journal). Requiring agreement
            # with an untrustworthy hint before accepting a good binding is what
            # let every subsequent handoff on a worktree silently fail to retire
            # its predecessor (permanently, since a failed attempt was still
            # recorded as "handled") -- the hint is no longer load-bearing here.
            old_pane = binding.get("pane_id")
            mux_session = binding.get("session_name")
            predecessor_pid = binding.get("copilot_pid")
            predecessor_start = str(binding.get("copilot_start_time") or "").strip() or None
    rc, response = _handoff_cutover_spawn_result(
        argparse.Namespace(
            seed=request.get("seed"),
            worktree_id=request.get("worktree_id"),
            session_id=predecessor_session,
            handoff_token=request.get("token"),
            mux_session=None,
            require_mux_identity=False,
            old_pane=old_pane,
            retire_pane=None,
            successor_verified=False,
            retire_reason=None,
            expected_copilot_pid=predecessor_pid,
            expected_copilot_start_time=predecessor_start,
            dry_run=False,
            json=True,
        )
    )
    candidate_session = str(response.get("candidate_session") or "").strip() if rc == 0 else ""
    if candidate_session and response.get("old_pane"):
        _monitor_retire_handoff_predecessor(
            {
                "handoff_token": request.get("token"),
                "worktree_id": request.get("worktree_id"),
                "predecessor_session_id": predecessor_session,
                "predecessor_pid": predecessor_pid,
                "predecessor_start_time": predecessor_start,
                "retire_pane": response.get("old_pane"),
                "mux_session": mux_session or response.get("session"),
                "successor_session_id": candidate_session,
                "retire_reason": "monitor-successor-candidate",
            }
        )
    return rc, response


def _monitor_maybe_trigger_handoff_cutover(path: str, *, governance: loop_governance_mod.LoopGovernance | None = None) -> None:
    """Pick up one actionable pending handoff for ``path`` if the monitor owns it."""
    # Stage D: status_bar_cli is cluster-free.
    from . import status_bar_cli as _status_bar_cli

    record = _self_override("_find_record_for_path", _status_bar_cli._find_record_for_path)(path)
    if record is None:
        return
    _monitor_maybe_process_handoff_record(record, governance=governance)


def _monitor_maybe_process_handoff_record(
    record: tracking.WorktreeRecord,
    *,
    governance: loop_governance_mod.LoopGovernance | None = None,
) -> None:
    """Run the monitor's handoff retire/spawn checks for one tracking record."""
    _need("loop_governance_mod")
    # Stage D: status_monitor_runtime is cluster-free.
    from . import status_monitor_runtime as _smr

    retire_request = _monitor_pending_handoff_predecessor_retire(record)
    if retire_request is not None:
        loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:handoff-predecessor-retire")
        _monitor_retire_handoff_predecessor(retire_request)
    request = _self_override("_monitor_pending_handoff_request", _smr._monitor_pending_handoff_request)(record)
    if request is None:
        return
    loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:handoff-cutover")
    _monitor_trigger_handoff_cutover(request)


def _monitor_sweep(
    mux_bin: str | None,
    token: str,
    prefix: str,
    ctx_done: set[str],
    interval: float = 15,
    picker_projects: set[str] | None = None,
    catalog_observer: Callable[[set[str]], object] | None = None,
    pane_observer: Callable[[str, str], object] | None = None,
    segment_cache: _StatusSegmentCache | None = None,
    published: dict[tuple[str, str], str] | None = None,
    incarnations: dict[str, str] | None = None,
    session_projects: dict[str, str] | None = None,
    project_lock: contextlib.AbstractContextManager[object] | None = None,
    lifecycle_priority: threading.Event | None = None,
    governance: loop_governance_mod.LoopGovernance | None = None,
    managed_mux_cache: ManagedMuxCache | None = None,
    config_cache_for_project: Callable[[str], ConfigCacheSession] | None = None,
    roster_publisher: Callable[[], object] | None = None,
    roster_failure: Callable[[Exception], object] | None = None,
) -> int:
    """One coalescing pass over the Step 4 served-session union."""
    _need("cfg", "contextlib", "git_ops", "loop_governance_mod", "sessions", "tracking")
    from . import config_cache as _config_cache, list_cli as _list_cli, mux_status_link as _mux_status_link, psmux_observation as _psmux_obs, resident_push as _resident_push, status_bar_cli as _status_bar_cli, status_monitor_runtime as _smr, status_updater_cli as _status_updater_cli
    from .worktrees_producer import publish_project_rosters

    _monitor_list_sessions = _self_override("_monitor_list_sessions", _smr._monitor_list_sessions)
    _monitor_registry_dir = _self_override("_monitor_registry_dir", _smr._monitor_registry_dir)
    _activate_project_for_path = _self_override("_activate_project_for_path", _status_updater_cli._activate_project_for_path)
    _monitor_mux_set = _self_override("_monitor_mux_set", _smr._monitor_mux_set)
    _read_monitor_registry = _self_override("_read_monitor_registry", _smr._read_monitor_registry)
    _manager_owned_mapping_for_session = _self_override("_manager_owned_mapping_for_session", _smr._manager_owned_mapping_for_session)
    _monitor_managed_session_union = _self_override("_monitor_managed_session_union", _smr._monitor_managed_session_union)
    _monitor_unmanaged_live_sessions = _self_override("_monitor_unmanaged_live_sessions", _smr._monitor_unmanaged_live_sessions)
    _monitor_prune_registry_sessions = _self_override("_monitor_prune_registry_sessions", _smr._monitor_prune_registry_sessions)
    _monitor_update_session_incarnations = _self_override("_monitor_update_session_incarnations", _smr._monitor_update_session_incarnations)
    _warm_list_cache_for_active_project = _self_override("_warm_list_cache_for_active_project", _list_cli._warm_list_cache_for_active_project)
    _render_status_segment = _self_override("_render_status_segment", _status_bar_cli._render_status_segment)
    _render_status_context = _self_override("_render_status_context", _status_bar_cli._render_status_context)
    _publish_managed_session_status = _self_override("_publish_managed_session_status", _mux_status_link.publish_managed_session_status)
    publish_mux_observation: Callable[[
        str, dict[str, tuple[int, str]] | None, Callable[[set[str]], object] | None,
        Callable[[], None], Callable[[Exception], object] | None,
    ], int | None] = _smr.publish_mux_observation

    reg_dir = _monitor_registry_dir()
    registry = _read_monitor_registry(reg_dir)
    served: list[tuple[str, str]] = []
    managed_entries, observed_sessions, managed_served = _monitor_managed_session_union(
        managed_mux_cache, registry
    )
    unmanaged_live_wt: set[str] = set()
    live: dict[str, tuple[int, str]] = {}
    stale_sessions: list[str] = []
    if mux_bin:
        with _psmux_obs.sweep_display_scope():
            observed_live = _monitor_list_sessions(mux_bin)
            observed = publish_mux_observation(
                mux_bin, observed_live, catalog_observer, lambda: publish_project_rosters(
                    picker_projects or set(), interval=interval, project_lock=project_lock,
                    lifecycle_priority=lifecycle_priority, governance=governance,
                    segment_cache=segment_cache, config_cache_for_project=config_cache_for_project,
                    roster_publisher=roster_publisher, warm_list_cache=_warm_list_cache_for_active_project,
                ) if roster_publisher is not None else None, roster_failure,
            )
        if observed is not None:
            return observed
        live = cast(dict[str, tuple[int, str]], observed_live)
        from .status_monitor_discovery import discover_connected_worktrees

        def _before_discover() -> None:
            loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:discover-connected-mux")

        registry.update(discover_connected_worktrees(
            live, mux_bin, managed_mux_cache, registered_paths=registry, registration_dir=reg_dir,
            before_discover=_before_discover,
        ))
        managed_entries, managed_observed, managed_served = _monitor_managed_session_union(
            managed_mux_cache, registry
        )
        observed_sessions |= managed_observed
        unmanaged_live_wt, stale_sessions = _monitor_unmanaged_live_sessions({n for n in live if n.startswith("wt-")}, registry, managed_entries, managed_mux_cache=managed_mux_cache)
        observed_sessions |= unmanaged_live_wt
    if stale_sessions:
        loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:prune-registry")
        _resident_push.notify_ended(registry, stale_sessions, live)
        _monitor_prune_registry_sessions(reg_dir, registry, stale_sessions, ctx_done, incarnations, published)
    if mux_bin:
        served = [(s, p) for s, p in registry.items() if s in unmanaged_live_wt and p]
        if catalog_observer is not None:
            catalog_observer(observed_sessions)
    if incarnations is not None:
        _monitor_update_session_incarnations(
            incarnations, live, unmanaged_live_wt, managed_entries, ctx_done, published
        )
    served.extend(managed_served)
    if session_projects is not None:
        registered_paths: set[str] = set()
        for path in registry.values():
            if not path:
                continue
            try:
                registered_paths.add(os.path.normcase(os.path.realpath(path)))
            except (OSError, ValueError):
                continue
        for _sess, path in served:
            if not path:
                continue
            try:
                registered_paths.add(os.path.normcase(os.path.realpath(path)))
            except (OSError, ValueError):
                continue
        for key in list(session_projects):
            if key not in registered_paths:
                session_projects.pop(key, None)
    warm_projects: dict[str, str | None] = {
        project: None for project in (picker_projects or set())
    }
    served_path_keys: set[str] = set()
    for sess, path in served:
        if pane_observer is not None:
            pane_observer(sess, path)
        context_value = None
        segment_value = ""
        project = None
        managed_entry = managed_entries.get(sess)
        manager_owned = bool(managed_entry) or bool(_manager_owned_mapping_for_session(sess, managed_mux_cache=managed_mux_cache))
        _wait_for_lifecycle_priority(lifecycle_priority)
        with project_lock if project_lock is not None else contextlib.nullcontext():
            try:
                path_key = os.path.normcase(os.path.realpath(path))
                managed_entry = managed_entry or {}
                project = managed_entry.get("project")
                if (not isinstance(project, str) or not project) and session_projects is not None:
                    project = session_projects.get(path_key)
                if not project and segment_cache is not None and git_ops._windows_observation():
                    project = segment_cache.project_for_observation_path(path)
                    if not project and (segment_cache.observation_busy() or segment_cache.observation_blocked("", path)):
                        continue
                if project:
                    cfg.set_active_project(project)
                else:
                    _activate_project_for_path(path, force=True)
                    project = cfg.project_name()
                    if session_projects is not None:
                        session_projects[path_key] = project
                served_path_keys.add(path_key)
                warm_projects.setdefault(project, path)
            except Exception:
                pass
            config_scope = _config_cache.project_scope(config_cache_for_project, project)
            with config_scope:
                cleanup_blocked = (
                    segment_cache is not None
                    and git_ops._windows_observation()
                    and segment_cache.observation_blocked(project or "", path)
                )
                if sess not in ctx_done and not cleanup_blocked:
                    try:
                        context_value = _render_status_context(path, plain=False)
                    except Exception:
                        pass
                try:
                    if segment_cache is not None:
                        segment_value = segment_cache.get(path)
                    else:
                        loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:render-status")
                        segment_value = _render_status_segment(
                            path, fetch=False, plain=False, no_title=False, persist_title=True
                        )
                except loop_governance_mod.StatusMonitorGovernanceDeferred:
                    raise
                except getattr(git_ops, "push_timeout").ObservationCleanupError as error:
                    if segment_cache is None:
                        raise
                    segment_cache.retain_unclaimed_cleanup(project or "", path, error)
                    segment_value = segment_cache.pending_segment_for_path(path)
                except getattr(git_ops, "push_timeout").ObservationCleanupPending:
                    if segment_cache is None:
                        raise
                    segment_value = segment_cache.pending_segment_for_path(path)
                except Exception:
                    pass
                cleanup_blocked = (
                    segment_cache is not None and git_ops._windows_observation()
                    and segment_cache.observation_blocked(project or "", path)
                )
                if mux_bin and not cleanup_blocked:
                    try:
                        _monitor_maybe_trigger_handoff_cutover(path, governance=governance)
                    except loop_governance_mod.StatusMonitorGovernanceDeferred:
                        raise
                    except Exception:
                        pass

        def _publish(option: str, value: str, session: str = sess) -> bool:
            key = (session, option)
            if published is not None and published.get(key) == value:
                return True
            success = _monitor_mux_set(cast(str, mux_bin), session, option, value)
            if published is not None and success:
                published[key] = value
            return success

        values = {"@aw_updater": token, "@aw_updater_prefix": prefix, "@aw_seg": segment_value}
        if context_value is not None:
            values["@aw_ctx"] = context_value

        manager_result = _publish_managed_session_status(
            managed_mux_cache=managed_mux_cache,
            project=project,
            path=path,
            session_name=sess,
            worktree_id=managed_entry.get("worktree_id") if isinstance(managed_entry, dict) else None,
            values=values,
            published=published,
            prefix=prefix,
            token=token,
            resolve_worktree_id=tracking.find_worktree_id_by_cwd,
            before_publish=lambda: loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:publish-status"),
        )
        if manager_owned:
            if manager_result is not None and manager_result.get("context_published"):
                ctx_done.add(sess)
            continue
        if manager_result is None:
            loop_governance_mod.recheck_status_monitor(governance, "pre-mutation:publish-status")
            _publish("@aw_updater", token)
            _publish("@aw_updater_prefix", prefix)
            if context_value is not None and _publish("@aw_ctx", context_value):
                ctx_done.add(sess)
            _publish("@aw_seg", segment_value)
        elif manager_result.get("context_published"):
            ctx_done.add(sess)
    # A pending-handoff worktree that this tick's served-pane pass never
    # observed (dormant since the last sweep, or missed by a stale project
    # scope) can still need its cutover check run -- that is the whole point
    # of this pass (#handoff-cutover-head-misalignment). But it must never
    # attempt live cutover choreography (subprocess mux queries, a spawn, a
    # retire) against a worktree that is not *actually* sitting in a live mux
    # session right now: mirror the served-pane pass's own ``if mux_bin:``
    # gate, then positively confirm liveness with ``has_mux_session`` per
    # worktree rather than only inferring dormancy from "not in the served
    # set" (served can miss a genuinely live session for reasons unrelated to
    # whether it is safe to act -- e.g. a stale project scope on this tick).
    if mux_bin:
        use_live_mux = getattr(sessions.has_mux_session, "__module__", "").endswith(".sessions")
        scan_projects = [] if (use_live_mux and not any(n.startswith("wt-") for n in live)) else list(warm_projects)
        active_project = cfg.active_project()
        if scan_projects or not use_live_mux or any(n.startswith("wt-") for n in live):
            if active_project and active_project not in scan_projects:
                scan_projects.append(active_project)
        for project in scan_projects:
            _wait_for_lifecycle_priority(lifecycle_priority)
            with project_lock if project_lock is not None else contextlib.nullcontext():
                try:
                    if (segment_cache is not None and git_ops._windows_observation()
                            and segment_cache.observation_blocked(project)):
                        continue
                    cfg.set_active_project(project)
                    config_scope = _config_cache.project_scope(config_cache_for_project, project)
                    # One per-project config cache for the listing AND handoff processing.
                    with config_scope:
                        records = tracking.list_records(cfg.tracking_dir(), copy_records=False) if getattr(tracking.list_records, "__module__", "").endswith(".tracking") else tracking.list_records(cfg.tracking_dir())
                        for record in records:
                            if not record.pending_handoffs and not any(
                                getattr(h, "state", None) != "cancelled"
                                for h in (getattr(record, "handoffs", None) or ())
                            ):
                                continue
                            worktree_path = getattr(record, "worktree_path", None)
                            if worktree_path:
                                try:
                                    if os.path.normcase(os.path.realpath(worktree_path)) in served_path_keys:
                                        continue
                                except (OSError, ValueError):
                                    pass
                            if not record.pending_handoffs and _monitor_pending_handoff_predecessor_retire(record) is None:
                                continue
                            try:
                                if not (sessions.mux_session_name(record.worktree_id) in live if use_live_mux else sessions.has_mux_session(record.worktree_id)):
                                    continue
                            except Exception:
                                continue
                            if (segment_cache is not None and git_ops._windows_observation()
                                    and segment_cache.observation_blocked(project, worktree_path)):
                                continue
                            import copy as _copy; _monitor_maybe_process_handoff_record(_copy.deepcopy(record), governance=governance)
                except loop_governance_mod.StatusMonitorGovernanceDeferred:
                    raise
                except Exception:
                    pass
    publish_project_rosters(
        warm_projects, interval=interval, project_lock=project_lock,
        lifecycle_priority=lifecycle_priority, governance=governance,
        segment_cache=segment_cache, config_cache_for_project=config_cache_for_project,
        roster_publisher=roster_publisher, warm_list_cache=_warm_list_cache_for_active_project,
    )
    return len(served)


# _StatusSegmentCache compatibility re-export is served lazily via _main_lazy_exports.


_HOOK_WRITE_TOOLS = frozenset(
    {
        "create",
        "edit",
        "str_replace",
        "str_replace_editor",
        "str_replace_based_edit_tool",
        "write",
        "write_file",
        "insert",
        "apply_patch",
        "new_file",
        "multi_edit",
    }
)
_HOOK_SHELL_TOOLS = frozenset(
    {
        "bash",
        "sh",
        "shell",
        "powershell",
        "pwsh",
        "cmd",
        "run",
        "run_command",
        "execute",
        "exec",
        "terminal",
    }
)


def _hook_payload_cwd(payload: dict[str, Any]) -> str:
    return str(payload.get("workingDirectory") or payload.get("cwd") or os.getcwd())


def _session_lifecycle_metadata(payload: dict[str, Any]) -> tuple[str, dict[str, str]]:
    metadata = payload.get("_agentWorktrees")
    if not isinstance(metadata, dict):
        metadata = {}
    version = metadata.get("pluginVersion")
    environment = metadata.get("environment")
    normalized_environment = (
        {
            str(key): str(value)
            for key, value in environment.items()
            if isinstance(key, str) and isinstance(value, str)
        }
        if isinstance(environment, dict)
        else {}
    )
    return version if isinstance(version, str) else "", normalized_environment


def _session_lifecycle_launch_key(payload: dict[str, Any], version: str) -> str:
    _need("hashlib")
    import math
    import struct

    session_id = payload.get("sessionId")
    cwd = payload.get("cwd")
    source = payload.get("source", "")
    timestamp = payload.get("timestamp")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(cwd, str)
        or not os.path.isabs(cwd)
        or not isinstance(source, str)
        or not version
        or isinstance(timestamp, bool)
        or not isinstance(timestamp, (int, float))
        or not math.isfinite(timestamp)
    ):
        return ""
    try:
        canonical_cwd = os.path.realpath(cwd)
    except OSError:
        return ""
    timestamp_text = (
        str(timestamp)
        if isinstance(timestamp, int)
        else f"f64:{struct.pack('>d', timestamp).hex()}"
    )
    identity = json.dumps(
        [session_id, canonical_cwd, source, version, timestamp_text],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(identity).hexdigest()


def _write_session_lifecycle_snapshot(
    name: str,
    payload: dict[str, Any],
    output_text: str,
) -> None:
    # Stage D: status_monitor_runtime is cluster-free.
    from . import status_monitor_runtime as _smr

    _aw_runtime_home = _self_override("_aw_runtime_home", _smr._aw_runtime_home)

    version, _environment = _session_lifecycle_metadata(payload)
    if not version:
        try:
            version = (_aw_runtime_home() / "current-version").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            version = ""
    launch_key = _session_lifecycle_launch_key(payload, version)
    if not launch_key:
        return
    root = _aw_runtime_home() / ".session-context"
    target = root / f"{name}-{launch_key}.json"
    temporary = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    try:
        root.mkdir(parents=True, exist_ok=True)
        temporary.write_text(
            json.dumps(
                {"launchKey": launch_key, "output": output_text},
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        os.replace(temporary, target)
    except OSError:
        try:
            temporary.unlink()
        except OSError:
            pass


def _registration_nudge_context(cwd: str) -> str:
    _need("git_ops", "inst", "no_window_kwargs", "subprocess")
    try:
        result = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=2,
            **no_window_kwargs(),
        )
        if result.returncode != 0 or not result.stdout.strip():
            return ""
        top = Path(result.stdout.strip()).resolve()
        anchor = git_ops.resolve_to_anchor(top)
        name = anchor.name
        if not name:
            return ""
        projects = inst.read_projects_registry().get("projects", {})
        if isinstance(projects, dict) and name in projects:
            return ""
        import hashlib

        # Stage D: status_monitor_runtime is cluster-free.
        from . import status_monitor_runtime as _smr

        marker_dir = _self_override("_aw_runtime_home", _smr._aw_runtime_home)() / ".register-nudged"
        marker = marker_dir / hashlib.sha1(str(top).encode("utf-8")).hexdigest()
        if marker.exists():
            return ""
        marker_dir.mkdir(parents=True, exist_ok=True)
        marker.touch(exist_ok=True)
        return (
            f"This repo ({name}) is not a registered agent-worktrees project. "
            "To enable isolated, concurrent worktree sessions (create/finalize "
            "+ the PR flow), register it once from the repo root: "
            f"agent-worktrees register {name} . This is an onboarding nudge "
            "only -- nothing has been registered, and agent-worktrees never "
            "auto-adopts a repo."
        )
    except Exception:
        return ""


class _HookProcessGroupOptions(TypedDict, total=False):
    start_new_session: bool
    creationflags: int


class _ProvisionProcessOptions(_HookProcessGroupOptions, total=False):
    env: dict[str, str]
    stdin: int
    cwd: str


def _start_project_session_hook(
    cwd: str,
    environment: dict[str, str],
) -> subprocess.Popen[str] | None:
    # Stage D: status_updater_cli is cluster-free.
    _need("cfg", "shutil", "subprocess")
    from . import status_updater_cli as _status_updater_cli

    try:
        _self_override("_activate_project_for_path", _status_updater_cli._activate_project_for_path)(cwd, force=True)
        project = cfg.project_name()
    except Exception:
        return None
    script = (
        cfg.project_dir(project)
        / "hooks"
        / ("session-start.ps1" if os.name == "nt" else "session-start.sh")
    )
    if not script.is_file():
        return None
    if os.name == "nt":
        shell = shutil.which("pwsh") or shutil.which("powershell.exe")
        argv = [shell, "-NoLogo", "-NoProfile", "-File", str(script)] if shell else []
    else:
        shell = shutil.which("bash")
        argv = [shell, str(script)] if shell else []
    if not argv:
        return None
    child_environment = dict(environment)
    group_kwargs: _HookProcessGroupOptions = (
        {"start_new_session": True}
        if os.name == "posix"
        else {
            "creationflags": getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",  # headless-guard: allow bounded hook child in its own process group while stdout/stderr stay piped
                0,  # headless-guard: allow: bounded hook process group plus the resident headless-child guard
            )
        }
    )
    try:
        return subprocess.Popen(
            argv,
            cwd=cwd,
            env=child_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            **group_kwargs,
        )
    except OSError:
        return None


def _finish_project_session_hook(
    process: subprocess.Popen[str] | None,
    deadline: float | None,
) -> tuple[dict[str, Any], str]:
    _need("signal", "subprocess")
    if process is None:
        return {}, ""
    remaining = max(0.1, deadline - time.time() - 0.25) if deadline is not None else 10.0
    try:
        stdout, stderr = process.communicate(timeout=remaining)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                getattr(os, "killpg")(getattr(os, "getpgid")(process.pid), getattr(signal, "SIGKILL"))
            else:
                process.send_signal(getattr(signal, "CTRL_BREAK_EVENT"))
        except (OSError, ProcessLookupError):
            process.kill()
        try:
            process.communicate(timeout=0.25)
        except subprocess.TimeoutExpired:
            process.kill()
            if process.stdout:
                process.stdout.close()
            if process.stderr:
                process.stderr.close()
        return {}, "[agent-worktrees] Project session-start hook timed out.\n"
    hook_result: dict[str, Any] = {}
    try:
        value = json.loads(stdout.strip() or "{}")
        if isinstance(value, dict):
            hook_result = value
    except ValueError:
        stderr += stdout
    diagnostic = stderr
    if process.returncode != 0:
        diagnostic += (
            f"[agent-worktrees] Project session-start hook exited {process.returncode}.\n"
        )
    return hook_result, diagnostic


def _anchor_hygiene_diagnostic(cwd: str) -> str:
    try:
        from . import anchor_hygiene

        report = anchor_hygiene.check_anchor(cwd)
    except Exception:
        return ""
    messages = []
    if report.is_behind:
        messages.append(
            "[agent-worktrees] Anchor repo is "
            f"{report.behind_count} commit(s) behind "
            f"{report.tracking or 'upstream'}: {report.anchor_path}"
        )
    if report.dirty_files:
        messages.append(
            f"[agent-worktrees] Anchor repo has uncommitted work: {report.anchor_path}"
        )
    if report.stash_entries:
        messages.append(f"[agent-worktrees] Anchor repo has stash entries: {report.anchor_path}")
    return "".join(f"{message}\n" for message in messages)


def _migrate_legacy_marketplace_overrides(payload: dict[str, Any], cwd: str) -> None:
    """One-time cleanup of a marker left by the retired marketplace_overrides
    mechanism.

    A repo's ``.github/copilot/settings.local.json`` may still carry the
    now-defunct ``_agentWorktreesMarketplaceOverrides`` marker and its
    absolute ``directory``-source entries from a prior version of this
    plugin. Left in place, those entries would keep shadowing the repo's own
    committed marketplace declaration with a stale, anchor-pinned path
    forever, since nothing produces or refreshes that marker anymore. This
    retires exactly the marker-owned values that are still unmodified and
    removes the marker; any operator edit to a managed key is preserved
    untouched, matching ``_retire_invalid_pair_overlay_locked``'s own
    retirement contract. Idempotent and a silent no-op once migrated.
    """
    output_text = "{}"
    try:
        from . import knowledge_plugins as kp

        output_path = Path(cwd).resolve() / ".github" / "copilot" / "settings.local.json"
        if output_path.is_file():
            with kp._overlay_transaction(output_path):
                existing = kp._load_json_object(output_path)
                marker = existing.get("_agentWorktreesMarketplaceOverrides")
                previous = marker.get("marketplaces") if isinstance(marker, dict) else None
                if isinstance(marker, dict) and marker.get("version") == 1 and isinstance(previous, dict):
                    marketplaces = kp._dict_setting(existing, "extraKnownMarketplaces", output_path)
                    kp._retire_previous(marketplaces, previous)
                    result = dict(existing)
                    result.pop("_agentWorktreesMarketplaceOverrides", None)
                    if marketplaces:
                        result["extraKnownMarketplaces"] = marketplaces
                    else:
                        result.pop("extraKnownMarketplaces", None)
                    if kp._write_overlay(output_path, result):
                        output_text = json.dumps(
                            {
                                "additionalContext": (
                                    "Agent Worktrees retired a legacy local "
                                    f"marketplace source override in {output_path}. "
                                    "Restart Copilot CLI for the committed "
                                    "marketplace source to take effect."
                                )
                            }
                        )
    except Exception:
        pass
    _write_session_lifecycle_snapshot("marketplace-overrides-migration", payload, output_text)


def _reconcile_knowledge_plugin_overlay(payload: dict[str, Any], cwd: str) -> None:
    """Keep the lifecycle receipt; creation and explicit Sync own composition."""
    _write_session_lifecycle_snapshot("knowledge-plugin-overlay", payload, "{}")


def _provisioning_status_diagnostic(cwd: str) -> str:
    # Stage D: status_monitor_runtime is cluster-free.
    from . import status_monitor_runtime as _smr

    _aw_runtime_home = _self_override("_aw_runtime_home", _smr._aw_runtime_home)

    status = _aw_runtime_home() / "logs" / "provision-status.json"
    try:
        previous = json.loads(status.read_text(encoding="utf-8"))
        if (
            isinstance(previous, dict)
            and previous.get("ok") is False
            and os.path.normcase(os.path.realpath(str(previous.get("repo") or "")))
            == os.path.normcase(os.path.realpath(cwd))
        ):
            failed = ", ".join(
                str(item.get("service"))
                for item in previous.get("failed", [])
                if isinstance(item, dict) and item.get("service")
            ) or str(previous.get("reason") or "unknown failure")
            return (
                "[agent-worktrees] Previous background provisioning failed: "
                f"{failed}. Inspect {_aw_runtime_home() / 'logs'} and rerun "
                "reconcile-plugins.\n"
            )
    except (OSError, UnicodeError, ValueError, TypeError):
        pass
    return ""


def _start_provisioning_if_needed(
    cwd: str,
    session_environment: dict[str, str] | None = None,
    *,
    include_status_diagnostic: bool = True,
    process_holder: list[subprocess.Popen[bytes]] | None = None,
    skip_preview: bool = False,
) -> str:
    # Stage D: status_monitor_runtime is cluster-free.
    _need("detached_kwargs", "subprocess", "windowless_python_env")
    from . import status_monitor_runtime as _smr

    session_environment = session_environment or {}
    if (
        session_environment.get("WORKTREE_NO_RECONCILE") == "1"
        or session_environment.get("WORKTREE_NO_PROVISION") == "1"
    ):
        return ""
    runtime_root = _self_override("_aw_runtime_home", _smr._aw_runtime_home)()
    status = runtime_root / "logs" / "provision-status.json"
    diagnostic = _provisioning_status_diagnostic(cwd) if include_status_diagnostic else ""
    services: str | None = ""
    if not skip_preview:
        try:
            from .session_provisioning import preview_services

            services = preview_services(cwd)
        except Exception as exc:
            return diagnostic + (f"[agent-worktrees] Runtime provisioning preview failed: {exc}\n")
        if services is None:
            return diagnostic
    status.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    log = status.parent / f"provision-{stamp}.log"
    from .session_provisioning import reconciliation_argv

    argv = reconciliation_argv(
        _self_override("_windowless_python", _smr._windowless_python)(),
        runtime_root, cwd, status,
    )
    env = dict(os.environ)
    env.update(windowless_python_env(sys.executable))
    kwargs: _ProvisionProcessOptions = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "cwd": os.path.expanduser("~"),
    }
    kwargs.update(cast(_ProvisionProcessOptions, detached_kwargs(breakaway=True)))
    try:
        stdout = log.open("w", encoding="utf-8")
        stderr = log.with_suffix(".log.err").open("w", encoding="utf-8")
        try:
            process = subprocess.Popen(argv, stdout=stdout, stderr=stderr, **kwargs)
            if process_holder is not None:
                process_holder.append(process)
        finally:
            stdout.close()
            stderr.close()
        spawned = True
    except Exception:
        spawned = False
    if not spawned:
        diagnostic += "[agent-worktrees] Could not start background provisioning.\n"
    elif skip_preview:
        diagnostic += "[agent-worktrees] Background reconciliation launched.\n"
    elif services:
        diagnostic += f"[agent-worktrees] Provisioning runtime(s) in background: {services}\n"
    return diagnostic


_PROVISIONING_WORKERS_LOCK = threading.Lock()
_PROVISIONING_WORKERS: set[str] = set()


def _schedule_provisioning_if_needed(
    cwd: str,
    session_environment: dict[str, str] | None = None,
    *,
    start_event: threading.Event | None = None,
) -> str:
    session_environment = dict(session_environment or {})
    if (
        session_environment.get("WORKTREE_NO_RECONCILE") == "1"
        or session_environment.get("WORKTREE_NO_PROVISION") == "1"
    ):
        return ""
    diagnostic = _provisioning_status_diagnostic(cwd)
    key = os.path.normcase(os.path.realpath(cwd))
    with _PROVISIONING_WORKERS_LOCK:
        if key in _PROVISIONING_WORKERS:
            return diagnostic
        _PROVISIONING_WORKERS.add(key)

    def _worker() -> None:
        try:
            if start_event is not None:
                start_event.wait()
            process_holder: list[subprocess.Popen[bytes]] = []
            worker_diagnostic = _start_provisioning_if_needed(
                cwd,
                session_environment,
                include_status_diagnostic=False,
                process_holder=process_holder,
            )
            if worker_diagnostic:
                # Stage D: status_monitor_runtime is cluster-free.
                from . import status_monitor_runtime as _smr

                log = _self_override("_aw_runtime_home", _smr._aw_runtime_home)() / "logs" / "provision-preview.log"
                try:
                    log.parent.mkdir(parents=True, exist_ok=True)
                    with log.open("a", encoding="utf-8") as stream:
                        stream.write(
                            f"{datetime.now(timezone.utc).isoformat()} {cwd}\n{worker_diagnostic}"
                        )
                except OSError:
                    pass
            if process_holder:
                process_holder[-1].wait()
        finally:
            with _PROVISIONING_WORKERS_LOCK:
                _PROVISIONING_WORKERS.discard(key)

    try:
        threading.Thread(
            target=_worker,
            name="agent-worktrees-provision-preview",
            daemon=True,
        ).start()
    except (OSError, RuntimeError) as exc:
        with _PROVISIONING_WORKERS_LOCK:
            _PROVISIONING_WORKERS.discard(key)
        diagnostic += (
            f"[agent-worktrees] Could not schedule background provisioning preview: {exc}\n"
        )
    return diagnostic


def _run_session_lifecycle(
    payload: dict[str, Any],
    *,
    deadline: float | None = None,
    provisioning_start_event: threading.Event | None = None,
    plugin_related_anchors: list[str] | None = None,
) -> dict[str, Any]:
    _need("cfg", "profile_assignment", "terminal_identity")
    cwd = _hook_payload_cwd(payload)
    _version, session_environment = _session_lifecycle_metadata(payload)
    prior_project = cfg.active_project()
    diagnostics = ""
    result: dict[str, Any] = {}
    project_process = None
    _write_session_lifecycle_receipt(payload, "started")
    terminal_identity.record_session_terminal(payload, session_environment)
    try:
        project_process = _start_project_session_hook(cwd, session_environment)
        from . import session_context as _session_context

        machine_project = cfg.active_project()
        diagnostics += _session_context.publish_machine_context(payload)
        nudge = _registration_nudge_context(cwd)
        _write_session_lifecycle_snapshot(
            "register-nudge",
            payload,
            json.dumps({"additionalContext": nudge}) if nudge else "{}",
        )

        _migrate_legacy_marketplace_overrides(payload, cwd)
        _reconcile_knowledge_plugin_overlay(payload, cwd)

        from . import local_cache_refresh

        diagnostics += local_cache_refresh.sessionstart_diagnostic(
            cwd, deadline=deadline, session_id=payload.get("sessionId"),
        ) or ""

        registration_args = argparse.Namespace(
            worktree_id=None,
            session_id=payload.get("sessionId"),
            cwd=cwd,
            stdin=False,
            pid=None,
            pane=(session_environment.get("TMUX_PANE") or session_environment.get("PSMUX_PANE")),
            launch_id=session_environment.get("WORKTREE_LAUNCH_ID"),
            assignment_token=session_environment.get(profile_assignment.ASSIGNMENT_TOKEN_ENV),
            emit_context=True,
            handoff_token=None,
            handoff_candidate_token=session_environment.get(_SESSION_HANDOFF_TOKEN),
            result_holder=[],
            resident_environment=True,
            hook_payload=payload,
            plugin_related_anchors=plugin_related_anchors,
        )
        try:
            # Prefer an already-bound cmd_register_session global (real or
            # test-monkeypatched, see test_hook_ipc.py); globals().get()
            # avoids __getattr__'s eager full load. Fall back to a direct
            # import if unbound (why session_inspection_cli isn't in
            # _CLUSTER_FREE_MODULES).
            _register_session_fn = globals().get("cmd_register_session")
            if _register_session_fn is None:
                from . import session_binding_cli as _session_binding_cli

                _register_session_fn = _session_binding_cli.cmd_register_session
            registration_code = _register_session_fn(registration_args)
            if registration_code not in (0, None):
                diagnostics += "[agent-worktrees] Session registration was refused; native activation is unconfirmed.\n"
        except Exception as exc:
            diagnostics += f"[agent-worktrees] Session registration failed: {exc}\n"
        registration_output = (
            registration_args.result_holder[-1] if registration_args.result_holder else "{}"
        )
        _write_session_lifecycle_snapshot("register-session", payload, registration_output or "{}")
        if cfg.active_project() != machine_project:
            diagnostics += _session_context.publish_machine_context(payload)

        if deadline is None or time.time() < deadline - 1.0:
            diagnostics += _anchor_hygiene_diagnostic(cwd)
        if deadline is None or time.time() < deadline - 1.0:
            if provisioning_start_event is None:
                diagnostics += _start_provisioning_if_needed(
                    cwd, session_environment, skip_preview=True,
                )
            else:
                diagnostics += _schedule_provisioning_if_needed(
                    cwd,
                    session_environment,
                    start_event=provisioning_start_event,
                )
    except Exception as exc:
        diagnostics += f"[agent-worktrees] Session lifecycle failed: {exc}\n"
    finally:
        project_result, project_diagnostic = _finish_project_session_hook(
            project_process, deadline
        )
        result.update(project_result)
        diagnostics += project_diagnostic
        _write_session_lifecycle_receipt(payload, "completed")
        cfg.set_active_project(prior_project)
    if diagnostics:
        result["_stderr"] = diagnostics
    return result


def _load_hook_client_module() -> ModuleType | None:
    _need("cfg")
    import importlib.util

    candidates = [
        Path(__file__).resolve().parent / "_runtime_assets" / "scripts" / "hook_client.py",
    ]
    try:
        candidates.append(cfg.install_dir() / "bin" / "hook_client.py")
    except Exception:
        pass
    candidates.append(Path(__file__).resolve().parents[2] / "scripts" / "hook_client.py")
    for path in candidates:
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location(
            "_agent_worktrees_resident_hook_client", path
        )
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    return None


class _ResidentHookPolicy:
    """Warm hook policy inputs that previously required per-event discovery."""

    def __init__(self, hook_client: ModuleType | None, ttl: float = 300.0) -> None:
        from .native_tool_policy import snapshot_revision

        self.hook_client = hook_client
        self.native_revision = snapshot_revision(hook_client)
        self.ttl = ttl
        self._anchors: tuple[float, tuple[int, int] | None, list[dict[str, Any]]] = (0.0, None, [])
        self._plugin_related_anchors: list[str] | None = None

    def _module(self, name: str) -> ModuleType | None:
        if self.hook_client is None:
            return None
        return cast(ModuleType | None, self.hook_client._load_sibling(name))

    def ready(self) -> bool:
        return self.hook_client is not None and all(
            self._module(name) is not None
            for name in (
                "statelessness_guard.py",
                "cross_repo_guard.py",
                "anchor_write_guard.py",
                "pr_supersede_guard.py",
                "nudge_status.py",
            )
        )

    def plugin_related_anchors(self) -> list[str]:
        if self._plugin_related_anchors is None:
            from . import related

            self._plugin_related_anchors = related.installed_plugin_related_anchors()
        return self._plugin_related_anchors

    def anchors(self) -> list[dict[str, Any]]:
        from . import registry_paths

        now = time.monotonic()
        module = self._module("anchor_write_guard.py")
        registry_root = registry_paths.registry_root()
        source = module._repos_yaml(registry_root) if module else None
        try:
            stat = source.stat() if source else None
            identity = (stat.st_mtime_ns, stat.st_size) if stat else None
        except OSError:
            identity = None
        if now - self._anchors[0] < self.ttl and identity == self._anchors[1]:
            return self._anchors[2]
        value = module.load_worktree_anchors(registry_root) if module else []
        self._anchors = (now, identity, value)
        return cast(list[dict[str, Any]], value)

    def guarded_roots(self, cwd: str) -> list[dict[str, Any]]:
        from . import registry_paths

        module = self._module("cross_repo_guard.py")
        root = module.find_repo_root(cwd) if module else None
        if root is None:
            return []
        return cast(list[dict[str, Any]], cast(ModuleType, module).load_guarded_roots(
            str(root), Path.home(), registry_root=registry_paths.registry_root(),
        ))

    def pre(self, payload: dict[str, Any]) -> dict[str, Any]:
        tool = str(payload.get("toolName") or payload.get("tool_name") or "").lower()
        may_write = tool in _HOOK_WRITE_TOOLS or tool in _HOOK_SHELL_TOOLS
        combined: dict[str, Any] = {}
        for name in ("statelessness_guard.py", "cross_repo_guard.py", "anchor_write_guard.py", "pr_supersede_guard.py"):
            module = self._module(name)
            if module is None:
                continue
            kwargs = {"anchors": self.anchors() if may_write else []} if name == "anchor_write_guard.py" else {}
            try:
                decision = module.decide(payload, home=Path.home(), **kwargs)
            except Exception:
                continue
            if isinstance(decision, dict) and decision:
                combined = cast(ModuleType, self.hook_client)._merge_pre_decisions(combined, decision)
                if combined.get("permissionDecision") == "deny":
                    break
        return combined

    def post(self, payload: dict[str, Any], deadline: float | None = None) -> dict[str, Any]:
        module = self._module("nudge_status.py")
        if module is None:
            return {}

        def find_record(cwd: str, home: Path) -> tuple[str, Path] | None:
            directory = module._follow(home, cfg.tracking_dir(), project=True)
            if directory is None:
                return None
            wt_id = tracking.find_worktree_id_by_cwd(cwd, directory=directory)
            path = directory / f"{wt_id}.yaml"
            return (wt_id, path) if wt_id and path.is_file() else None

        try:
            forwarded = getattr(module, "forwarded_env", None)
            text = module.decide(
                {**payload, "cwd": _hook_payload_cwd(payload)}, env=forwarded(payload) if callable(forwarded) else None,
                home=Path.home(), tracking_lookup=find_record, deadline=deadline, resident=True,
            )
        except Exception:
            return {}
        return {"additionalContext": text} if text else {}

    def binding_nudge(self, decide: Callable[..., Any], cwd: str, deadline: float | None) -> dict[str, Any]:
        from contextlib import contextmanager

        from .install_root import home_dir

        @contextmanager
        def follow_scope() -> Iterator[Callable[[Path], Path | None] | None]:
            runtime = self._module("hook_runtime.py")
            scope = getattr(runtime, "resident_writer_scope", None)
            if runtime is None or not callable(scope):
                yield None
                return
            home = home_dir()
            with scope(home) as admitted:
                yield (lambda path: runtime.follow_project_path(home, path)) if admitted else None

        return cast(dict[str, Any], decide(cwd, deadline=deadline, scope=follow_scope()))

    def native_batch_targets(self, payload: dict[str, Any], *, include_shell: bool = False) -> list[str] | None:
        from .hook_ipc import HookUnavailable

        if (forms := self._module("tool_call_forms.py")) is None:
            raise HookUnavailable
        try:
            if include_shell:
                return cast(list[str] | None, forms.mixed_mutation_targets(payload, allowed_tools=_HOOK_WRITE_TOOLS | _HOOK_SHELL_TOOLS | {"view", "rg", "glob"}, classify=self.mutation_targets))
            return cast(list[str] | None, forms.native_mutation_targets(payload, write_tools=_HOOK_WRITE_TOOLS, cwd=_hook_payload_cwd(payload)))
        except ValueError as exc:
            raise HookUnavailable from exc

    def mutation_targets(self, payload: dict[str, Any]) -> list[str] | None:
        tool = str(payload.get("toolName") or payload.get("tool_name") or "").lower()
        if tool in _HOOK_WRITE_TOOLS:
            args = payload.get("toolArgs") or payload.get("tool_input") or {}
            cwd = _hook_payload_cwd(payload)
            forms = self._module("tool_call_forms.py")
            if forms is None:
                return None
            try:
                targets = forms.write_targets(tool, args)
            except ValueError:
                return None
            return [
                path if os.path.isabs(path) else os.path.join(cwd, path)
                for path in targets
            ] or [cwd]
        if tool not in _HOOK_SHELL_TOOLS:
            return []
        module = self._module("statelessness_guard.py")
        shell = self._module("anchor_write_guard.py")
        if module is None or shell is None:
            return None
        args = module._as_args(payload.get("toolArgs") or payload.get("tool_input") or {})
        command = module._pick(args, module.CMD_ARG_KEYS)
        if command is not None and tool not in {"bash", "sh", "powershell", "pwsh"}:
            return None if module._WRITE_VERBS.search(command) else []
        return None if command is None or shell.shell_may_mutate(command, tool, legacy_writes=module._WRITE_VERBS) else []


def _resident_hook_decision(
    kind: str,
    payload: dict[str, Any],
    *,
    segment_cache: _StatusSegmentCache,
    policy: _ResidentHookPolicy,
    deadline: float | None = None,
    provisioning_start_event: threading.Event | None = None,
) -> dict[str, Any]:
    _need("cfg", "git_ops")
    if kind == "preToolUse":
        from .native_tool_policy import dispatch_pre

        return dispatch_pre(policy, payload, deadline)

    if kind in {"nativeToolMutation", "nativeToolBatchMutation", "shellToolMutation", "mixedToolBatchMutation"}:
        tool = payload.get("toolName") or payload.get("tool_name")
        batch = kind in {"nativeToolBatchMutation", "mixedToolBatchMutation"}
        if (batch and "toolCalls" not in payload) or (
            not batch and (
                not isinstance(tool, str) or tool.lower() not in (
                    _HOOK_SHELL_TOOLS if kind == "shellToolMutation" else _HOOK_WRITE_TOOLS
                )
                or "toolCalls" in payload
            )
        ):
            from .hook_ipc import HookUnavailable

            raise HookUnavailable
        targets = policy.native_batch_targets(payload, include_shell=kind == "mixedToolBatchMutation") if batch else policy.mutation_targets(payload)
        if targets is None:
            segment_cache.invalidate_all()
        else:
            for target in targets:
                segment_cache.invalidate(target)
        return {}

    # Stage D: status_updater_cli/session_binding_cli are cluster-free.
    from . import session_binding_cli as _session_binding_cli
    from . import status_updater_cli as _status_updater_cli

    _activate_project_for_path = _self_override("_activate_project_for_path", _status_updater_cli._activate_project_for_path)
    _bind_nudge_decision = _self_override("_bind_nudge_decision", _session_binding_cli._bind_nudge_decision)

    cwd = _hook_payload_cwd(payload)
    if kind == "snapshot" and git_ops._windows_observation():
        segment = segment_cache.snapshot(cwd)
        if segment is not None:
            return {"segment": segment}
    previous_project = cfg.active_project()
    segment_cache.activate_hook_project(cwd, _activate_project_for_path)
    try:
        if kind == "postToolUse":
            targets = policy.mutation_targets(payload)
            if targets is None:
                segment_cache.invalidate_all()
            else:
                for target in targets:
                    segment_cache.invalidate(target)
            advisory = policy.post(payload, deadline)
            binding = policy.binding_nudge(_bind_nudge_decision, cwd, deadline) if (
                cfg.active_project() or not git_ops._windows_observation()
            ) else {}
            if advisory and binding:
                a = str(advisory.get("additionalContext") or "")
                b = str(binding.get("additionalContext") or "")
                return {"additionalContext": "\n\n".join(x for x in (a, b) if x)}
            return advisory or binding
        if kind == "snapshot":
            return {"segment": segment_cache.get(cwd)}
        if kind == "sessionStart":
            return _run_session_lifecycle(
                payload,
                deadline=deadline,
                provisioning_start_event=provisioning_start_event,
                plugin_related_anchors=policy.plugin_related_anchors(),
            )
        if kind == "sessionEnd":
            if not sys.platform.startswith("linux"):
                return {"_stderr": "[agent-worktrees] Native source-bound sessionEnd is unqualified here.\n"}
            holder: list[dict[str, Any]] = []
            code = _session_binding_cli.cmd_deregister_session(argparse.Namespace(
                worktree_id=None, session_id=payload.get("sessionId"), cwd=cwd,
                stdin=False, resident_environment=True, hook_payload=payload,
                result_holder=holder, launch_id=None, source_bound=True,
            ))
            if code:
                return {"_stderr": "[agent-worktrees] Native source-bound sessionEnd failed.\n"}
            result = holder[-1] if holder else {
                "lifecycle": "unconfirmed", "reason": "unbound-session",
            }
            if result.get("lifecycle") == "unconfirmed":
                result["_stderr"] = "[agent-worktrees] Original sessionEnd source is unconfirmed; activation retained.\n"
            return result
        return {}
    finally:
        cfg.set_active_project(previous_project)


_RESIDENT_LIFECYCLE_RUNWAY_S = 1.0


def _resident_hook_lock_timeout(kind: str, remaining: float) -> float:
    if kind == "sessionStart":
        return max(0.0, remaining - _RESIDENT_LIFECYCLE_RUNWAY_S)
    return min(0.05, remaining)


def _resident_hook_should_yield(kind: str, priority_event: threading.Event) -> bool:
    return kind != "sessionStart" and priority_event.is_set()


def _wait_for_lifecycle_priority(priority_event: threading.Event | None) -> None:
    while priority_event is not None and priority_event.is_set():
        time.sleep(0.01)


def _claim_resident_lifecycle(
    payload: dict[str, Any],
    claims: dict[str, float],
    *,
    now: float | None = None,
) -> tuple[str, bool]:
    current = time.monotonic() if now is None else now
    for expired in [key for key, deadline in claims.items() if deadline <= current]:
        claims.pop(expired, None)
    version, _environment = _session_lifecycle_metadata(payload)
    launch_key = _session_lifecycle_launch_key(payload, version)
    if launch_key and launch_key in claims:
        return launch_key, False
    if launch_key:
        claims[launch_key] = float("inf")
    return launch_key, True


_RESIDENT_LIFECYCLE_DEDUPE_S = 60.0


def _release_resident_lifecycle(
    launch_key: str,
    claims: dict[str, float],
    *,
    completed: bool,
    now: float | None = None,
) -> None:
    if not launch_key:
        return
    if completed:
        current = time.monotonic() if now is None else now
        claims[launch_key] = current + _RESIDENT_LIFECYCLE_DEDUPE_S
    else:
        claims.pop(launch_key, None)


# resident monitor surface is componentized into status_monitor_runtime.py.

# list/read surfaces are componentized into list_cli.py.


# claim/follow-up surfaces are componentized into claims_cli.py and follow_ups_cli.py.


# create/run/sync worktree operations are componentized into worktree_ops_cli.py.


# ═══════════════════════════════════════════════════════════════════════════
# cleanup
# ═══════════════════════════════════════════════════════════════════════════


def _local_claimant_alive(owner_ref: str) -> bool | None:
    """Same-machine claimant-liveness probe (thin alias, resource-claims).

    Delegates to :func:`claimant.local_claimant_alive`. Kept as a module-level
    name for the fast, no-SSH display paths (list bucket, cleanup print line).
    The reap *decision* uses the remote-capable
    :func:`claimant.resolve_claimant_alive` instead.
    """
    _need("claimant_mod")
    return claimant_mod.local_claimant_alive(owner_ref)


def _reap_worktree(
    rec: tracking.WorktreeRecord,
    info: git_ops.WorktreeStateInfo,
    repo: cfg.RepoConfig,
    tracking_path: Path,
) -> tuple[int, list[str]]:
    """Compatibility entrypoint for the shared physical reaper."""
    from .cleanup_reap import reap_worktree
    return reap_worktree(rec, info, repo, tracking_path)


def reap_one(
    wt_id: str,
    *,
    force: bool = False,
    include_unused: bool = False,
    include_conversations: bool = False,
    reconcile_prs: bool = False,
    automatic: bool = False,
) -> dict[str, Any]:
    """Reap a single worktree by ID and return a JSON-ready result dict.

    Re-checks prune-safety (defense in depth: the picker only sends cleanable
    ids, but a stray call must never reap unsafe work) unless ``force``; an
    active session is never reaped even with ``force``. This is the pure
    result-returning core shared by the ``cleanup --worktree-id`` CLI and the
    picker's in-process local Cleanup executor.
    """
    _need("cfg", "claimant_mod", "fin", "git_ops", "hydration_catalog", "prune", "sessions", "tracking", "worktree_identity")
    # Import the owner directly so cleanup stays cluster-free.
    from . import cleanup_gc_cli as _cleanup_gc_cli
    from . import cleanup_reap as _cleanup_reap
    from . import worktree_git_facts

    _revalidate_cleanup_safety = _self_override("_revalidate_cleanup_safety", _cleanup_gc_cli._revalidate_cleanup_safety)

    config = cfg.load_config()
    repo = config.default_repo
    tracking_path = cfg.tracking_dir()

    wt_id = worktree_identity._resolve_worktree_id(wt_id)
    yaml_path = tracking_path / f"{wt_id}.yaml"

    def _result(payload: dict[str, Any]) -> dict[str, Any]:
        payload.setdefault("worktree_id", wt_id)
        return payload

    if not yaml_path.exists():
        return _result(
            {
                "ok": False,
                "removed": False,
                "skipped": False,
                "reason": f"worktree not found: {wt_id}",
            }
        )
    rec = tracking.load_record(yaml_path)
    if rec.kind in tracking.MANAGED_KINDS:
        return _result(
            {
                "ok": False,
                "removed": False,
                "skipped": True,
                "reason": f"agent-owned {rec.kind} worktree (use the System menu)",
            }
        )

    if fetch_err := _cleanup_reap.fetch_cleanup_target(config, repo):
        return _result({"ok": False, "removed": False, "skipped": False, "reason": fetch_err})
    upstream = f"{repo.remote}/{repo.default_branch}"

    session_ctx = sessions.scan_sessions_fast([rec])
    active_paths = _build_active_paths([rec], session_ctx)
    turns = session_ctx.turn_count.get(sessions._normalize_path(rec.worktree_path), 0)

    if reconcile_prs and rec.prs:
        lookup = _make_pr_lookup(config)
        # Best-effort reconcile write (#4547): a status-render side effect.
        # Reconcile unlocked (provider I/O), then re-apply the deltas onto a
        # fresh snapshot under a best-effort lock so a concurrent foreground
        # verb is never clobbered; skip on contention (self-heals next pass).
        prune.reconcile_and_persist_best_effort(rec, lookup)

    if rec.worktree_path and Path(rec.worktree_path).exists():
        info = git_ops.classify_worktree(
            rec.worktree_path,
            rec.branch,
            fetch=False,
            remote=repo.remote,
            default_branch=repo.default_branch,
            active_paths=active_paths,
        )
        info = worktree_git_facts.apply_tracking_override(rec, info)
    elif rec.status == "finalized" and not hydration_catalog.is_dehydrated(rec):
        info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.COMPLETED)
    else:  # revalidation refuses a dehydrated checkout even with force
        held = hydration_catalog.is_dehydrated(rec)
        info = git_ops.WorktreeStateInfo(state=git_ops.WorktreeState.DEHYDRATED if held else git_ops.WorktreeState.GONE)

    # An active session is never reaped, even with force.
    if info.state == git_ops.WorktreeState.ACTIVE:
        return _result(
            {
                "ok": False,
                "removed": False,
                "skipped": True,
                "reason": "active Copilot session in use",
                "bucket": "active",
            }
        )
    if not force:
        if info.state == git_ops.WorktreeState.GONE:
            if rec.branch and not git_ops.is_branch_merged(
                rec.branch,
                upstream,
                cwd=repo.anchor,
            ):
                return _result(
                    {
                        "ok": False,
                        "removed": False,
                        "skipped": True,
                        "reason": "branch has unmerged commits (worktree dir missing)",
                    }
                )
        else:
            disp = prune.cleanup_disposition(
                rec,
                info,
                turn_count=turns,
                include_unused=include_unused,
                include_conversations=include_conversations,
                claimant_alive=claimant_mod.resolve_claimant_alive,
                paired_sibling_final=prune.default_paired_sibling_final,
            )
            if not disp.cleanable:
                return _result(
                    {
                        "ok": False,
                        "removed": False,
                        "skipped": True,
                        "reason": disp.reason,
                        "bucket": disp.bucket,
                    }
                )

    lock = cast("type[FinalizeLock]", getattr(fin, "FinalizeLock"))(Path(repo.worktree_root) / ".finalize.lock")
    try:
        lock.acquire()
    except TimeoutError:
        return _result(
            {
                "ok": False,
                "removed": False,
                "skipped": False,
                "reason": "timed out waiting for finalization lock",
            }
        )
    try:
        result = _revalidate_cleanup_safety(
            wt_id,
            repo=repo,
            tracking_path=tracking_path,
            force=force,
            include_unused=include_unused,
            include_conversations=include_conversations,
            **({"automatic": True} if automatic else {}),
            reap=lambda latest, fresh_info: _reap_worktree(
                latest, fresh_info, repo, tracking_path),
        )
        if not result.cleanable:
            return _result(
                {
                    "ok": False,
                    "removed": False,
                    "skipped": True,
                    "reason": result.reason,
                    "bucket": result.bucket,
                }
            )
        failures = result.failures
        warnings = result.warnings
        info = cast(git_ops.WorktreeStateInfo, result.info)
        git_ops.prune_worktrees(cwd=repo.anchor)
    finally:
        lock.release()

    return _result(
        {
            "ok": failures == 0,
            "removed": True,
            "skipped": False,
            "state": info.state.value,
            "warnings": warnings,
        }
    )


def _iso_epoch(ts: str | None) -> float | None:
    """Parse an ISO-8601 tracking timestamp to epoch seconds, or ``None``."""
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts).timestamp()
    except (ValueError, TypeError):
        return None


# #713: a finalized/idle session is only reaped once it has been quiet this
# long, so a session whose Copilot is still working (mid-turn, background task,
# scheduled prompt -> fresh pane activity) is never killed out from under it.
# The operator sets the window; the future inactivity monitor reuses it.
REAP_IDLE_GRACE_SECS = 6 * 3600


def reap_orphan_mux_sessions(
    *,
    dry_run: bool = False,
    only_id: str | None = None,
    worktree_ids: set[str] | None = None,
    include_manager_owned: bool = False,
    idle_grace_secs: float = REAP_IDLE_GRACE_SECS,
    now: float | None = None,
) -> dict[str, Any]:
    """Reap leaked tmux/psmux sessions whose worktree is gone or done **and idle**.

    Enumerates live ``wt-<id>`` multiplexer sessions and kills those that no
    longer have an owning, resumable worktree -- the *finalized-still-present*
    orphans plus untracked / path-missing leaks (issue #713) -- **but only once
    the session has been quiet for ``idle_grace_secs``**. Without the idle gate a
    finalized-from-inside session whose Copilot is still working (you finalized
    the PR but the agent is mid-task, or a scheduled prompt is pending) would be
    killed the moment it's unattended; closing a tab is meant to *preserve* a
    live session, not end it. The same predicate runs at both worktree lifecycle
    boundaries -- picker launch (:func:`_run_new_picker`) and session end
    (:func:`_sweep_orphans_on_exit`, #2149) -- so idle orphans are reaped on a
    natural cadence with **no persistent timer or daemon**.

    ``only_id`` / ``worktree_ids`` restrict the sweep to specific worktree sessions; the exact same
    spare-attached/system/active/**busy** predicate is applied. ``include_manager_owned`` lifts the normal
    "hands off Worktree-Manager-owned mux sessions" guard for the Manager's own cleanup lane only.

    **Conservative by design** -- a session is never reaped when:

    - a terminal client is **attached** (a human is using it),
    - Worktree Manager already owns the mux session via ``mux-mapping.json``, or its worktree record is
      ``kind: system`` (daemon-owned), still **active** (tracked, dir present), or **busy / unknown** within the grace window (never risk killing a session we can't prove is idle).

    Returns a JSON-ready dict:: {"available": bool, "reaped": ["<id>", ...], "skipped": [{"id": "<id>", "reason": "attached|system|active|busy|activity-unknown|manager-owned"}, ...], "errors": [{"id": "<id>", "reason": "..."}, ...]}
    """
    _need("activity", "cfg", "sessions", "tracking")
    all_sessions = sessions._list_mux_sessions()
    if all_sessions is None:
        return {"available": False, "reaped": [], "skipped": [], "errors": []}
    from . import managed_mux_registry
    now = time.time() if now is None else now
    activity_by_name = sessions._mux_session_activity()
    tracking_path = cfg.tracking_dir()
    by_id: dict[str, tracking.WorktreeRecord] = {
        rec.worktree_id: rec for rec in tracking.list_records(tracking_path)
    }
    # One reverse map, not a scan per session: the sweep is O(sessions x records) otherwise.
    by_session = sessions.mux_session_index(by_id)

    reaped: list[str] = []
    skipped: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    filtered_ids = set(worktree_ids or ())
    if only_id is not None:
        filtered_ids.add(only_id)
    for name, attached in all_sessions.items():
        if not name.startswith("wt-"):
            continue
        # Resolve against the tracked ids: `mux_session_name` maps `.` -> `_`,
        # so stripping the prefix would miss a dotted id's record and read as
        # "untracked" below -- which reaps a live, tracked session.
        wt_id = sessions.worktree_id_from_mux_session(name, index=by_session)
        if filtered_ids and wt_id not in filtered_ids:
            continue
        if not include_manager_owned and managed_mux_registry.live_mapping_for_session(name):
            skipped.append({"id": wt_id, "reason": "manager-owned"})
            continue
        if attached and attached > 0:
            skipped.append({"id": wt_id, "reason": "attached"})
            continue
        rec = by_id.get(wt_id)
        if rec is None:
            reason = "untracked"
        elif rec.kind in tracking.MANAGED_KINDS:
            skipped.append({"id": wt_id, "reason": rec.kind})
            continue
        elif rec.status in ("finalized", "complete", "completed"):
            reason = rec.status
        elif not (rec.worktree_path and Path(rec.worktree_path).exists()):
            reason = "gone"
        else:
            skipped.append({"id": wt_id, "reason": "active"})
            continue
        # Idle gate (#713): never reap a session that is still busy. Prefer the
        # mux's real pane-activity clock; fall back to the tracking record's
        # last-resumed/started time; if nothing is knowable, spare it.
        last_active: float | None = activity_by_name.get(name)
        if last_active is None and rec is not None:
            last_active = _iso_epoch(rec.last_resumed_at) or _iso_epoch(rec.started_at)
        if last_active is None:
            skipped.append({"id": wt_id, "reason": "activity-unknown"})
            continue
        if now - last_active < idle_grace_secs:
            skipped.append({"id": wt_id, "reason": "busy"})
            continue
        if dry_run:
            reaped.append(wt_id)
            continue
        if sessions.kill_tmux_session(wt_id):
            reaped.append(wt_id)
            # #4057: the wt-<id> mux is confirmably gone now (a successful,
            # idle-gated kill), so clear the cached liveness -- the "inactive at
            # reap/post-exit" write-point. This reaper is the shared sweep run at
            # BOTH lifecycle boundaries (session-end via _sweep_orphans_on_exit
            # and picker-launch), so it also covers post-exit transitively. A
            # value change, so it always persists (no throttle needed).
            tracking.stamp_mux_live(wt_id, False, sync=True)
            try:
                activity.log_event("mux_session_reaped", worktree_id=wt_id, reason=reason)
            except Exception:
                pass
        else:
            errors.append({"id": wt_id, "reason": f"kill failed ({reason})"})

    return {"available": True, "reaped": reaped, "skipped": skipped, "errors": errors}


# ═══════════════════════════════════════════════════════════════════════════
# Orphaned launcher-shell reaper (copilot-extensions #102)
# ═══════════════════════════════════════════════════════════════════════════
# After a worktree session ends cleanly its launcher shells (the pwsh running
# launch-session.ps1 and the `python -m agent_worktrees` waiter) exit with it.
# But a *force-closed* terminal (window closed with the X, a dropped SSH pipe)
# can strand them: the console dies, the shells are re-parented away from a now-
# dead pid, nothing runs under them -- yet they pin memory indefinitely. This
# sweep reclaims those, closing the same intent as the mux reaper
# (visions/agent-fabric §Features/reclaim-idle-process).
#
# SAFETY -- this KILLS processes, so it is engineered to fail SAFE. A live
# telemetry sampler was once wrongly killed because a non-elevated query made a
# hidden scheduled-task service (blank command line, exited parent) look exactly
# like an orphan. The lesson is baked in as independent layers, EVERY one of
# which must pass before a pid is even a candidate:
#   1. POSITIVE signature only. A pid is a candidate ONLY if its command line
#      positively matches an agent-worktrees launcher marker. A service with a
#      blank/absent command line can NEVER match -- we never reap "things that
#      merely look orphaned".
#   2. Service/daemon veto. A session-0 (service) pid, or one whose command line
#      bears a daemon/service/ACP marker, is skipped even if it matched (1).
#   3. Liveness gate. A shell with a live descendant (copilot/node, a mux
#      client, or an SSH/WSL transport) is a LIVE session and is always spared.
#   4. Self-preservation. The reaper never touches its own process tree.
#   5. Orphan + idle gates. Only a shell whose parent has exited AND that has
#      been alive past the grace window is eligible.
#   6. Dry-run by DEFAULT. Unlike the mux reaper, nothing is killed unless the
#      caller explicitly passes --yes; the default is a report.

REAP_SHELL_GRACE_SECS = 3600  # 1h: an orphaned launcher shell must be this old

# Process image names this reaper is willing to consider (lowercased).
_LAUNCHER_SHELL_NAMES = frozenset(
    {
        "pwsh.exe",
        "powershell.exe",
        "python.exe",
        "pwsh",
        "powershell",
        "python",
        "python3",
    }
)
# Command-line substrings that POSITIVELY identify an agent-worktrees launcher
# shell (lowercased match). Nothing is EVER reaped without one of these.
_LAUNCHER_SIGNATURES = ("launch-session", "-m agent_worktrees", "agent_worktrees.__main__")
# Command-line substrings that VETO a reap even when a launcher signature is
# present -- services/daemons, ACP/stdio sessions, and the reaper's own verbs.
_LAUNCHER_REAP_VETOES = (
    "serve-service",
    "agent_dispatch",
    "agent-dispatch",
    "telemetry",
    "status-updater",
    "status-monitor",
    "vault",
    "--acp",
    "--stdio",
    "reap-shells",
    "reap_shells",
    "reap-sessions",
)
# Descendant image names that mark a LIVE session under a launcher shell ->
# spare it. Deliberately broad: over-sparing is safe, over-reaping is not.
_LIVE_DESCENDANT_NAMES = ("copilot", "node", "tmux", "psmux", "ssh", "wsl")
# Concrete process images the enumerators must snapshot **in addition to**
# _LAUNCHER_SHELL_NAMES, purely so the live-descendant veto above can see them.
# They are never reap candidates (the candidate loop gates on
# _LAUNCHER_SHELL_NAMES); they exist only to make the parent/child table
# complete. Without them the veto is dead code: a launcher whose foreground
# child is `psmux attach-session` looked childless, so an attached, working
# session was reaped out from under its terminal -- killing the launcher shell
# while its mux client kept rendering, leaving the pane painted but the console
# handed back to the parent shell.
_LIVE_DESCENDANT_IMAGES = frozenset(
    name + suffix for name in _LIVE_DESCENDANT_NAMES for suffix in ("", ".exe")
)


def _ancestor_chain_intact(
    ppid: int,
    by_pid: dict[int, dict[str, Any]],
    pid_alive: Callable[[int], bool] | None,
) -> bool:
    """Whether ``ppid`` and every ancestor above it, as far as verifiable, is
    still alive -- i.e. whether the process whose parent is ``ppid`` is
    genuinely parented rather than an orphan whose immediate parent happens to
    still be a live (but itself orphaned/stuck) intermediate node.

    Walking past the immediate parent matters for exactly the launcher-shell
    chains this reaper targets: ``agent-worktrees.ps1 -> python -> python ->
    pwsh launch-session.ps1`` stacks several of *this reaper's own* process
    names on top of each other, so an intermediate hop's parent can be dead
    even while the immediate parent (one level down) is still alive.

    Without a real ``pid_alive`` probe (pure/test mode), this degrades to the
    original single-hop snapshot-membership check: a filtered snapshot cannot
    distinguish "not enumerated" from "dead" for anything beyond one hop, so
    walking further would misclassify a live-but-unenumerated terminal as
    dead. With a real probe, walking continues past the immediate parent as
    long as each hop it can still see in ``by_pid`` is confirmed alive,
    stopping (and assuming intact) the moment it runs off the edge of what
    was enumerated -- never the moment it merely can't verify further.
    """
    if pid_alive is None:
        return ppid in by_pid
    cur = ppid
    guard = 0
    while cur > 0 and guard < 128:
        if not bool(pid_alive(cur)):
            return False
        node = by_pid.get(cur)
        if node is None:
            return True  # edge of the snapshot; alive so far, can't see further
        next_ppid = int(node.get("ppid", -1) or -1)
        if next_ppid <= 0 or next_ppid == cur:
            return True  # reached the top of a fully-verified chain
        cur = next_ppid
        guard += 1
    return True


def select_orphan_launcher_shells(
    procs: list[dict[str, Any]],
    *,
    now: float,
    idle_grace_secs: float,
    self_pid: int,
    pid_alive: Callable[[int], bool] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Pure predicate: partition launcher shells into (reap, skipped).

    ``procs`` is a list of process dicts with keys ``pid``, ``ppid``, ``name``,
    ``cmdline``, ``create_epoch`` (float|None), ``session_id`` (int). Pure and
    deterministic -- no process I/O of its own -- so the full safety predicate is
    unit testable. ``skipped`` entries carry a ``reason`` for legibility.

    ``pid_alive`` is the **injected** parent-liveness probe. ``procs`` is a
    filtered snapshot (launcher shells plus live-descendant witnesses), so
    membership in it cannot answer "is this pid alive?": a launcher started from
    ``cmd.exe``/``bash``/Windows Terminal has a parent that was never enumerated
    and so looks parentless, i.e. an orphan. Callers with a real process table
    pass a probe (``locks.pid_alive``); when it is ``None`` the check degrades to
    the snapshot-membership test, which keeps this function pure for tests.
    """
    by_pid = {int(p["pid"]): p for p in procs if p.get("pid") is not None}
    children: dict[int, list[int]] = {}
    for p in procs:
        children.setdefault(int(p.get("ppid", -1) or -1), []).append(int(p["pid"]))

    def _descendants(pid: int) -> set[int]:
        out: set[int] = set()
        stack = list(children.get(pid, []))
        while stack:
            c = stack.pop()
            if c in out or c == pid:
                continue
            out.add(c)
            stack.extend(children.get(c, []))
        return out

    def _ancestors(pid: int) -> set[int]:
        out: set[int] = set()
        cur, guard = pid, 0
        while cur in by_pid and guard < 128:
            pp = int(by_pid[cur].get("ppid", -1) or -1)
            if pp in out or pp <= 0:
                break
            out.add(pp)
            cur = pp
            guard += 1
        return out

    self_tree = {self_pid} | _descendants(self_pid) | _ancestors(self_pid)

    reap: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for p in procs:
        pid = int(p["pid"])
        name = (p.get("name") or "").lower()
        cmd = (p.get("cmdline") or "").lower()
        if name not in _LAUNCHER_SHELL_NAMES:
            continue  # not a shell we manage -- ignored silently, never listed
        if not any(sig in cmd for sig in _LAUNCHER_SIGNATURES):
            continue  # (1) no positive launcher signature -> never a candidate
        if pid in self_tree:
            skipped.append({"pid": pid, "reason": "self"})
            continue
        sid = p.get("session_id", -1)
        if int(sid if sid is not None else -1) == 0:
            skipped.append({"pid": pid, "reason": "service-session"})  # (2)
            continue
        if any(v in cmd for v in _LAUNCHER_REAP_VETOES):
            skipped.append({"pid": pid, "reason": "service-marker"})  # (2)
            continue
        live = False
        for d in _descendants(pid):
            dn = (by_pid.get(d, {}).get("name") or "").lower()
            if any(m in dn for m in _LIVE_DESCENDANT_NAMES):
                live = True
                break
        if live:
            skipped.append({"pid": pid, "reason": "live-descendant"})  # (3)
            continue
        ppid = int(p.get("ppid", -1) or -1)
        parent_alive = _ancestor_chain_intact(ppid, by_pid, pid_alive)
        if ppid > 0 and parent_alive:
            skipped.append({"pid": pid, "reason": "parent-alive"})  # (5)
            continue
        ce = p.get("create_epoch")
        if ce is None:
            skipped.append({"pid": pid, "reason": "age-unknown"})
            continue
        if now - float(ce) < idle_grace_secs:
            skipped.append({"pid": pid, "reason": "fresh"})  # (5)
            continue
        reap.append(p)
    return reap, skipped


def _enumerate_launcher_shells() -> list[dict[str, Any]] | None:
    """Snapshot launcher shells **plus live-session witness processes**.

    Returns a list of ``{pid, ppid, name, cmdline, create_epoch, session_id}``
    dicts, or ``None`` if enumeration is unavailable. Best-effort and never
    raises. The witness images (``_LIVE_DESCENDANT_IMAGES``: psmux/tmux/copilot/
    node) are included so :func:`select_orphan_launcher_shells` can see a live
    child; they are never reap candidates themselves.
    """
    _need("platform")
    if platform.system() == "Windows":
        return _enumerate_launcher_shells_windows()
    # Stage D: the real POSIX implementation lives in reap_cli.
    from . import reap_cli as _reap_cli

    return _self_override("_enumerate_launcher_shells_posix", _reap_cli._enumerate_launcher_shells_posix)()


def _enumerate_launcher_shells_windows() -> list[dict[str, Any]] | None:
    # No -Filter: candidate selection (name + positive command-line signature)
    # happens in select_orphan_launcher_shells, but the parent-alive check
    # needs to walk the FULL ancestor chain up to the real console host
    # (Windows Terminal/conhost/explorer/etc.) -- a filtered snapshot that
    # only ever contains launcher/witness images can't see past them, so a
    # stacked chain's true root (a dead terminal) would look unverifiable
    # rather than confirmed-dead. See _ancestor_chain_intact.
    _need("no_window_kwargs", "subprocess")
    ps = (
        "Get-CimInstance Win32_Process | "
        "Select-Object ProcessId,ParentProcessId,Name,CommandLine,SessionId,"
        "@{n='Create';e={try{([DateTimeOffset]$_.CreationDate)"
        ".ToUnixTimeSeconds()}catch{$null}}} | ConvertTo-Json -Compress -Depth 3"
    )
    try:
        out = subprocess.run(
            ["pwsh", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True,
            text=True,
            timeout=30,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    raw = (out.stdout or "").strip()
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        data = [data]
    procs: list[dict[str, Any]] = []
    for d in data:
        try:
            procs.append(
                {
                    "pid": int(d.get("ProcessId")),
                    "ppid": int(d.get("ParentProcessId") or -1),
                    "name": (d.get("Name") or "").lower(),
                    "cmdline": d.get("CommandLine") or "",
                    "create_epoch": (float(d["Create"]) if d.get("Create") is not None else None),
                    "session_id": int(d.get("SessionId") or -1),
                }
            )
        except (TypeError, ValueError):
            continue
    return procs


# sync/finalize picker helpers are componentized into worktree_ops_cli.py.


# ═══════════════════════════════════════════════════════════════════════════
# profiles (terminal-profile selection -- the Picker's Profiles grid column)
# ═══════════════════════════════════════════════════════════════════════════


def _resolve_copilot() -> str | None:
    """Resolve a runnable Copilot CLI executable, or ``None``.

    Thin delegate to the shared resolver in ``reconcile`` (used by both this
    update flow and the session-start provision path). Never installs Copilot --
    see ``reconcile.resolve_copilot`` (dotfiles#990).
    """
    from . import reconcile as _rc

    return _rc.resolve_copilot()


def _write_global_config(
    machine: str | None,
    plat: str,
    srcroot: Path | str,
) -> None:
    """Scaffold the global machine-wide config (~/.agent-worktrees/config.yaml).

    Carries machine-wide base settings (srcroot/platform and an explicit
    machine binding, when supplied) plus
    user-authored copilot_profiles -- the lowest config tier. This file is
    **user-owned**: the installer scaffolds it once when missing, then **never**
    overwrites it -- not even with ``--force`` (which targets installer-owned
    artifacts, not the user's global base settings). The only thing that should
    ever rewrite it is a deliberate schema migration. Always skips an existing
    file so user-added profiles are never clobbered.
    """
    _need("cfg")
    path = cfg.global_config_path()
    if path.exists():
        output.skipped(f"Global config exists at {path} (user-owned, left as-is)")
        return
    _p = "~/.agent-worktrees/config.yaml"  # marketplace-isolation: allow legacy-compatibility
    machine_line = f"machine: {machine}\n" if machine is not None else ""
    content = f"""# {_p}
# GLOBAL machine-wide agent-worktrees config (lowest precedence tier).
#
# Machine-wide defaults shared across every project on this machine. Per-repo
# settings layer on top: <anchor>/.agent-worktrees/config.yaml (the repo's own
# config) then ~/.<project>/config.yaml (machine-local override).

srcroot: {srcroot}
{machine_line}platform: {plat}

# Copilot backend profiles -- machine-wide (Tab to cycle in the picker).
# User-authored; uncomment and edit. Example:
# copilot_profiles:
#   - name: cloud
#     label: "Cloud (GitHub)"
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    output.changed(f"Written global config: {path}")


def _write_config(
    path: Path,
    repo_dir: Path,
    machine: str,
    plat: str,
    project: str,
    default_branch: str = "master",
    *,
    headless: bool = False,
    no_terminal_profile: bool = False,
) -> None:
    """Write the machine-local per-project config YAML.

    Machine-wide fields (srcroot/machine/platform/copilot_profiles) live in the
    global ~/.agent-worktrees/config.yaml; repo settings may live in-repo at
    <anchor>/.agent-worktrees/config.yaml. This file keeps only the project
    marker and machine paths (anchor / worktree_root). It does **not** stamp
    repo-invariant settings such as ``default_branch``: that is owned by the
    repo's in-repo ``.agent-worktrees/config.yaml`` and backfilled from
    ``repos.yaml`` by ``load_config``. Stamping ``default_branch`` here (from the
    ambient system git default, e.g. ``master``, when detection fell back)
    shadowed the correct in-repo value and broke ``create-pr`` against a
    non-existent ``origin/master`` (dotfiles #1090). The ``default_branch``
    parameter is retained for call-site compatibility but is no longer persisted.

    ``no_terminal_profile`` seeds an explicit empty ``terminal_profiles: []`` so
    the Windows-Terminal generator emits **no** profile for this project (used
    for a ``--no-agent`` adoption: worktree-managed + binstub, but nothing to
    launch from the terminal dropdown). An *absent* key applies the **default
    column** (minimal per-agent + bare cross-machine), so the empty list must be
    written explicitly to suppress.
    """
    wt_root = f"{repo_dir}.worktrees"

    headless_line = "headless: true\n" if headless else ""
    # Explicit empty selection = "no terminal profile for this project".
    # Absent would apply the default column (self launcher + remote shells), so
    # it must be written out to suppress.
    terminal_block = (
        "\n# No Windows Terminal profile for this project (--no-agent adoption):\n"
        "# an empty selection suppresses generation (absent applies the default).\n"
        "terminal_profiles: []\n"
        if no_terminal_profile
        else ""
    )
    content = f"""# ~/.{project}/config.yaml
# Machine-local config for {project} (overrides + machine paths only).
# Machine-wide defaults -> ~/.agent-worktrees/config.yaml.
# Repo settings may live in-repo -> <anchor>/.agent-worktrees/config.yaml.

repo_name: {project}
{headless_line}{terminal_block}
repos:
  {project}:
    anchor: {repo_dir}
    # worktree_root defaults to {wt_root} -- a sibling
    # <anchor>.worktrees dir, matching Copilot CLI's /worktree layout.
    # Uncomment and set an absolute path to override.
    remote: origin
"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    output.changed(f"Written config: {path}")


def build_parser() -> argparse.ArgumentParser:
    _need("activity", "launch_registry", "pane_lifecycle", "worktree_status_audit")
    _load_full_command_surface()
    parser = argparse.ArgumentParser(
        prog="agent-worktrees",
        description=(
            "Worktree session manager. Context resolves from the current "
            "directory, the way Git does: the target worktree and its anchor "
            "repo are discovered from CWD, never from ambient environment "
            "variables or the branch name."
        ),
        epilog=(
            "Global options (accepted before any command):\n"
            "  -p, --project NAME  Operate as if CWD were project NAME's anchor "
            "repo. When already inside one of NAME's worktrees, acts on that "
            "worktree (git '-C' semantics); otherwise resolves against NAME's "
            "anchor. This is what a project's own binstub injects, and it lets "
            "you act on another project's worktrees without leaving this one.\n"
            "  --version           Show build info and exit.\n"
            "\n"
            "With neither --project nor a project binstub, context is "
            "auto-derived from CWD (a managed repo must be discoverable from "
            "here, like Git's 'not a git repository')."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command", required=True)

    from . import pr_cli, resolve_cli, session_binding_cli, session_inspection_cli, session_tracking_cli
    from . import handoff_successor_repair_cli
    from . import agenda_cli, checkout_hydration_cli, handoff_head_observation, owner_observation_cli, record_cli, worktree_data_cli

    agenda_cli.add_parsers(sub)
    checkout_hydration_cli.add_parsers(sub)
    owner_observation_cli.add_parsers(sub)
    handoff_head_observation.add_parsers(sub)
    worktree_data_cli.add_parsers(sub)
    resolve_cli.add_parsers(sub)
    from . import launch_attempt_inspection
    launch_attempt_inspection.add_parsers(sub)

    p = sub.add_parser(
        "execution-leg",
        help="Inspect or mutate the provider-neutral execution leg for a worktree",
    )
    p.add_argument(
        "action",
        choices=["get", "set", "clear", "reserve", "renew", "release"],
    )
    p.add_argument("--worktree-id", required=True)
    p.add_argument("--provider")
    p.add_argument("--state", choices=["active", "disposed", "unknown"], default="active")
    p.add_argument("--binding-revision", type=int)
    p.add_argument("--blob-file")
    p.add_argument("--if-match-revision", type=int)
    p.add_argument("--operation", choices=["ensure", "dispose"])
    p.add_argument("--reservation-token")
    p.add_argument("--reservation-owner")
    p.add_argument("--reservation-owner-pid", type=int)
    p.add_argument("--reservation-owner-start-time")
    p.add_argument("--lease-seconds", type=int, default=_EXECUTION_LEG_RESERVATION_DEFAULT_SECONDS)
    p.add_argument("--json", action="store_true")

    from . import attribution_prepare_cli, identity_github_cli, identity_vault_cli
    attribution_prepare_cli.add_parsers(sub)
    identity_github_cli.add_parsers(sub)
    identity_vault_cli.add_parsers(sub)
    finalize_cli.add_parsers(sub)
    pr_state_cli.add_parsers(sub)
    status_cli.add_parsers(sub)
    status_bar_cli.add_parsers(sub)
    status_updater_cli.add_parsers(sub)
    status_monitor_cli.add_parsers(sub)
    historical_daemons_cli.add_parsers(sub)
    status_monitor_runtime.add_parsers(sub)
    status_monitor_reap_stale.add_parsers(sub)
    pane_lifecycle.register_cli(sub)
    handoff_cli.add_parsers(sub)
    from . import launch_seed_clear
    launch_seed_clear.add_parsers(sub)

    copilot_cli.add_copilot_parser(sub)

    list_cli.add_parsers(sub)
    claims_cli.add_parsers(sub)
    resource_producer_cli.add_parsers(sub)
    follow_ups_cli.add_parsers(sub)
    session_metadata_cli.add_parsers(sub)

    cleanup_gc_cli.add_parsers(sub)
    reap_cli.add_parsers(sub)
    reclaim_cli.add_parsers(sub)
    worktree_ops_cli.add_parsers(sub)
    handoff_successor_repair_cli.add_parsers(sub)

    picker_profiles_cli.add_parsers(sub)
    maintenance_cli.add_parsers(sub)

    installation_cli.add_parsers(sub)
    update_cli.add_parsers(sub)
    repository_setup.add_parsers(sub)

    context_cli.add_parsers(sub)
    services_cli.add_parsers(sub)
    repos_cli.add_parsers(sub)
    identifier_blocklist_cli.add_parsers(sub)
    copilot_identity_cli.add_parsers(sub)
    related_cli.add_parsers(sub)
    git_cli.add_parsers(sub)

    pr_cli.add_parsers(sub)
    # stage-update (background marketplace download; #1430 stage-then-join)
    sp = sub.add_parser("stage-update", help="Background-stage the plugin marketplace update (JSON status)", allow_abbrev=False)
    sp.add_argument("--auto", action="store_true", help="Automatic acquisition; honor the automatic-update hold")
    _sh_path = "~/.agent-worktrees/updater-status.json"  # marketplace-isolation: allow legacy
    sp.add_argument("--status", default=None, help=f"Status file path (defaults to {_sh_path})")
    sp.add_argument("--indicator-state", action="store_true",
                    help="Read only the Picker's version-indicator state instead of staging an update")
    sp.add_argument("--json", action="store_true", help="Echo the status dict to stdout")
    # reconcile-marketplaces -- retired (#2722); kept as a no-op compatibility
    # shim so a caller still running pre-upgrade script content (an in-flight
    # launch, or a stale deployed marketplace-overrides.ps1/.sh) doesn't
    # hard-fail with "Unknown subcommand" during the upgrade window.
    sp = sub.add_parser(
        "reconcile-marketplaces",
        help="Deprecated no-op (local marketplace source overrides were retired)",
    )
    sp.add_argument("--cwd", default=None, help=argparse.SUPPRESS)
    sp.add_argument("--stdin", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--session-start", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--ensure-ignored", action="store_true", help=argparse.SUPPRESS)
    sp.add_argument("--json", action="store_true", help=argparse.SUPPRESS)

    session_binding_cli.add_parsers(sub)
    session_inspection_cli.add_parsers(sub)
    from . import handoff_cancel_cli
    handoff_cancel_cli.add_parsers(sub)

    session_tracking_cli.add_parsers(sub)
    from . import session_observations_cli
    session_observations_cli.add_parsers(sub)
    record_cli.add_parsers(sub)
    worktree_status_audit.add_parsers(sub)

    activity.add_parsers(sub)

    # register-launch -- record this launch's own root pid (internal)
    launch_registry.add_parsers(sub)

    return parser


def _read_hook_stdin() -> dict[str, Any] | None:
    """Read and parse the Copilot hook JSON payload from stdin (best-effort).

    The Copilot CLI pipes a JSON object (sessionStart: ``{sessionId, cwd,
    source, ...}``) to the hook command's stdin.  Returns the parsed dict,
    or None when there is no payload / it isn't valid JSON.  Never raises.
    """
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return None
        raw = sys.stdin.read()
    except Exception:
        return None
    if not raw or not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _hook_event_timestamp(payload: dict[str, Any] | None) -> str | None:
    """Normalize a hook payload timestamp without using it for ordering."""
    if not payload:
        return None
    value = payload.get("timestamp")
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000
        try:
            return (
                datetime.fromtimestamp(seconds, tz=timezone.utc)
                .replace(tzinfo=None)
                .strftime("%Y-%m-%dT%H:%M:%S")
            )
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            return parsed.strftime("%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
    return None


# _emit_register_session_result compatibility re-export is served lazily via _main_lazy_exports.


# maintenance / doctor surfaces are componentized into maintenance_cli.py.


def _current_session_ids() -> set[str]:
    """Session ids that must never be GC'd: the running agent's own session."""
    sid = os.environ.get("COPILOT_AGENT_SESSION_ID")
    return {sid} if sid else set()


# maintenance / doctor surfaces are componentized into maintenance_cli.py.

# ── Lazy dispatch (agent-cli-lazy-dispatch effort, Phase 1) ────────────────
# Command -> (module, handler); modules expose add_parsers/register_cli. Regenerate by importing
# agent_worktrees.__main__ once (pays the full cost, offline), then for each
# parser module, building throwaway argparse subparsers and calling its own
# `add_parsers(sub)` to see which command names land in `sub.choices`;
# Cross-check COMMAND_MAP module/name; exclude inline build_parser parsers
# (activity, activity-log, stage-update,
# reconcile-marketplaces, execution-leg, copilot), commands whose handler is
# native to __main__ itself (resolve, handoff-trace), and commands that never
# reach COMMAND_MAP at all (their own hand-rolled manual-dispatch branches in
# main() -- services, repos, accounts, related, state-root,
# coordination-readiness, config-root, knowledge, git, pr*, worktree, lease,
# fleet, reconcile, delegates, hook -- each of those is fixed to do its own
# lazy `from . import <module>` at its own call site instead).
_LAZY_DISPATCH_TABLE: dict[str, tuple[str, str]] = {
    'worktree-data-read': ('worktree_data_cli', 'cmd_worktree_data'),
    'worktree-data-allocate': ('worktree_data_cli', 'cmd_worktree_data'),
    'worktree-observations': ('owner_observation_cli', 'cmd_observations'),
    'worktree-observation-history': ('owner_observation_cli', 'cmd_observations'),
    'agenda-publish': ('agenda_cli', 'cmd_agenda'),
    'agenda-read': ('agenda_cli', 'cmd_agenda'),
    'agenda-feed': ('agenda_cli', 'cmd_agenda'),
    'launch-attempts': ('launch_attempt_inspection', 'cmd_launch_attempts'),
    'dev-status': ('installation_cli', 'cmd_dev_status'),
    'dev-release': ('installation_cli', 'cmd_dev_release'),
    'anchor-check': ('maintenance_cli', 'cmd_anchor_check'),
    'attribution-audit': ('finalize_cli', 'cmd_attribution_audit'),
    'attribution-prepare': ('attribution_prepare_cli', 'cmd_attribution_prepare'),
    'identity-github': ('identity_github_cli', 'cmd_identity_github'),
    'identity-vault': ('identity_vault_cli', 'cmd_identity_vault'),
    'backfill-sessions': ('maintenance_cli', 'cmd_backfill_sessions'),
    'bind-nudge': ('session_binding_cli', 'cmd_bind_nudge'),
    'bind-session': ('session_binding_cli', 'cmd_bind_session'),
    'claimant-liveness': ('session_metadata_cli', 'cmd_claimant_liveness'),
    'claims': ('claims_cli', 'cmd_claims'),
    'resource-producer': ('resource_producer_cli', 'cmd_resource_producer'),
    'resource-relationship': ('resource_producer_cli', 'cmd_resource_relationship'),
    'worktree-allocation': ('resource_producer_cli', 'cmd_worktree_allocation'),
    'worktree-allocation-receive': ('resource_producer_cli', 'cmd_worktree_allocation_receive'),
    'cleanup': ('cleanup_gc_cli', 'cmd_cleanup'),
    'codename-lookup': ('session_metadata_cli', 'cmd_codename_lookup'),
    'conclude-disposable': ('session_tracking_cli', 'cmd_conclude_disposable'),
    'conclude-session': ('session_tracking_cli', 'cmd_conclude_session'),
    'config-migrate': ('maintenance_cli', 'cmd_config_migrate'),
    'create': ('worktree_ops_cli', 'cmd_create'),
    'move': ('worktree_ops_cli', 'cmd_move'),
    'create-pr': ('finalize_cli', 'cmd_create_pr'),
    'pr-publication-labels': ('finalize_cli', 'cmd_publication_labels'),
    **pr_author_commands.LAZY_DISPATCH,
    'deploy-instructions': ('context_cli', 'cmd_deploy_instructions'),
    'deregister-session': ('session_binding_cli', 'cmd_deregister_session'),
    'dev': ('maintenance_cli', 'cmd_dev'),
    'doctor': ('maintenance_cli', 'cmd_doctor'),
    'effort-focus': ('session_metadata_cli', 'cmd_effort_focus'),
    'embody': ('handoff_cli', 'cmd_embody'),
    'bridge-seed-settle': ('handoff_cli', 'cmd_bridge_seed_settle'),
    'launch-seed-clear': ('launch_seed_clear', 'clear_launch_seed'),
    'finalize': ('finalize_cli', 'cmd_finalize'),
    'follow-ups': ('follow_ups_cli', 'cmd_follow_ups'),
    'closeout-plan': ('closeout_plan_cli', 'cmd_closeout_plan'),
    'gc': ('cleanup_gc_cli', 'cmd_gc'),
    'get': ('context_cli', 'cmd_get'),
    'picker-bootstrap': ('context_cli', 'cmd_picker_bootstrap'),
    'picker-paths': ('context_cli', 'cmd_picker_paths'),
    'picker-reconcile-local': ('picker_reconcile_cli', 'cmd_picker_reconcile_local'),
    'repair-stale-anchor': ('context_cli', 'cmd_repair_stale_anchor'),
    'handoff-cutover': ('handoff_cli', 'cmd_handoff_cutover'),
    'handoffs-check': ('handoff_cli', 'cmd_handoffs_check'),
    'handoff-cutover-trigger': ('handoff_cli', 'cmd_handoff_cutover_trigger'),
    'head-session': ('session_tracking_cli', 'cmd_head_session'),
    'handoff-head-observation': ('handoff_head_observation', 'cmd_observation'),
    'history-digest': ('session_metadata_cli', 'cmd_history_digest'),
    'hygiene': ('maintenance_cli', 'cmd_hygiene'),
    'python-cache': ('python_cache_prune', 'cmd_python_cache'),
    'install': ('installation_cli', 'cmd_install'),
    'install-status': ('context_cli', 'cmd_install_status'),
    'installer-readiness': ('context_cli', 'cmd_installer_readiness'),
    'link-succession': ('session_tracking_cli', 'cmd_link_succession'),
    'list': ('list_cli', 'cmd_list'),
    'list-sessions': ('session_tracking_cli', 'cmd_list_sessions'),
    'machine-context': ('context_cli', 'cmd_machine_context'),
    'mark-complete': ('finalize_cli', 'cmd_mark_complete'),
    'note-handoff': ('session_binding_cli', 'cmd_note_handoff'),
    'cancel-handoff': ('handoff_cancel_cli', 'cmd_cancel_handoff'),
    'pane-create': ('pane_lifecycle', 'cmd_pane_create'),
    'pane-terminate': ('pane_lifecycle', 'cmd_pane_terminate'),
    'picker': ('picker_profiles_cli', 'cmd_picker'),
    'post-exit': ('finalize_cli', 'cmd_post_exit'),
    'pr-complete': ('pr_state_cli', 'cmd_pr_complete'),
    'pr-diff': ('pr_state_cli', 'cmd_pr_diff'),
    'pr-comment': ('pr_state_cli', 'cmd_pr_comment'),
    'pr-review': ('pr_state_cli', 'cmd_pr_review'),
    'pr-create': ('finalize_cli', 'cmd_create_pr'),
    'pr-abandon': ('pr_state_cli', 'cmd_pr_abandon'), 'pr-reconcile-creation': ('pr_state_cli', 'cmd_pr_reconcile_creation'),
    'pr-nudge': ('pr_state_cli', 'cmd_pr_nudge'),
    'pr-ready': ('pr_state_cli', 'cmd_pr_ready'),
    'pr-status': ('pr_state_cli', 'cmd_pr_status'),
    'pre-launch': ('update_cli', 'cmd_pre_launch'), 'prepare-plugin-payloads': ('plugin_preparation', 'command'), 'deploy-lease': ('deploy_lease', 'cmd_deploy_lease'), 'refresh-promoted-overlays': ('promoted_footprint_overlay', 'cmd_refresh_promoted_overlays'),
    'launch-update': ('update_launch_cli', 'cmd_launch_update'),
    'push-changes': ('finalize_cli', 'cmd_push_changes'),
    'reap-sessions': ('reap_cli', 'cmd_reap_sessions'),
    'reap-shells': ('reap_cli', 'cmd_reap_shells'), 'sweep-finished-sessions': ('cleanup_gc_cli', 'cmd_sweep_finished_sessions'), 'sweep-managed': ('cleanup_gc_cli', 'cmd_sweep_managed'),
    'recent-messages': ('session_tracking_cli', 'cmd_recent_messages'),
    'record': ('record_cli', 'cmd_record'),
    'reclaim': ('reclaim_cli', 'cmd_reclaim'), 'end-session': ('session_end', 'cmd_end_session'),
    'reconcile-binstubs': ('maintenance_cli', 'cmd_reconcile_binstubs'),
    'reconcile-plugins': ('update_cli', 'cmd_reconcile_request'),
    'reconcile-sessions': ('status_monitor_runtime', 'cmd_reconcile_sessions'),
    'register': ('installation_cli', 'cmd_register'),
    'register-launch': ('launch_registry', 'cmd_register_launch'),
    'register-project-entry': ('maintenance_cli', 'cmd_register_project_entry'),
    'register-session': ('session_binding_cli', 'cmd_register_session'),
    'remove-system': ('worktree_ops_cli', 'cmd_remove_system'),
    'remux': ('reclaim_cli', 'cmd_remux'),
    'repair': ('picker_profiles_cli', 'cmd_repair'),
    'resolve-handoff-successor': (
        'handoff_successor_repair_cli', 'cmd_resolve_handoff_successor',
    ),
    'restart': ('reclaim_cli', 'cmd_restart'),
    'run': ('worktree_ops_cli', 'cmd_run'),
    'session-binding': ('session_inspection_cli', 'cmd_session_binding'),
    'session-lifecycle': ('session_inspection_cli', 'cmd_session_lifecycle'),
    'session-lineage': ('session_inspection_cli', 'cmd_session_lineage'),
    'session-lock': ('session_metadata_cli', 'cmd_session_lock'),
    'session-recovery': ('session_inspection_cli', 'cmd_session_recovery'),
    'session-role': ('session_metadata_cli', 'cmd_session_role'),
    'session-tail': ('session_tracking_cli', 'cmd_session_tail'),
    'session-observations': ('session_observations_cli', 'cmd_session_observations'),
    'session-attention': ('session_observations_cli', 'cmd_session_attention'),
    'session-transcript': ('session_tracking_cli', 'cmd_session_transcript'),
    'set-pr': ('pr_state_cli', 'cmd_set_pr'),
    'status': ('status_cli', 'cmd_status'),
    'status-context': ('status_bar_cli', 'cmd_status_context'),
    'status-monitor': ('status_monitor_cli', 'cmd_status_monitor'),
    'status-monitor-cleanup': ('historical_daemons_cli', 'cmd_status_monitor_cleanup'),
    'status-monitor-restart': ('status_monitor_runtime', 'cmd_status_monitor_restart'),
    'status-monitor-reap-stale': ('status_monitor_reap_stale', 'cmd_status_monitor_reap_stale'),
    'status-segment': ('status_bar_cli', 'cmd_status_segment'),
    'status-updater': ('status_updater_cli', 'cmd_status_updater'),
    'sync': ('worktree_ops_cli', 'cmd_sync'),
    'uninstall': ('installation_cli', 'cmd_uninstall'),
    'uninstall-plugins': ('update_cli', 'cmd_uninstall_plugins'),
    'unregister': ('installation_cli', 'cmd_unregister'),
    'update': ('update_cli', 'cmd_update_request'),
    'trust-repository-configuration': ('repository_setup', 'cmd_trust_configuration'),
    'validate': ('picker_profiles_cli', 'cmd_validate'),
    'worktree-lineage': ('session_tracking_cli', 'cmd_worktree_lineage'),
    'worktree-status-audit': ('worktree_status_audit', 'cmd_worktree_status_audit'),
    'worktree-status-bundle': ('session_tracking_cli', 'cmd_worktree_status_bundle'),
}

# The complete set of top-level agent-worktrees verb literals -- exactly
# every real argparse subparser choice (build_parser()'s subs[0].choices),
# verified by regenerating _LAZY_DISPATCH_TABLE (see its own comment) and
# diffing against the real parser. This set's only job is
# `front_door_cli._worktrees_verbs()`'s "never treat a real worktrees verb as
# a routable sibling-plugin slug" exclusion check, done BEFORE any
# subcommand-specific dispatch -- it must stay cheap (no imports) or it would
# defeat lazy dispatch for every invocation, not just fast-tracked ones.
# Deliberately excludes manual-dispatch-only verbs that never register an
# argparse subparser choice at all (delegates, fleet, hook, lease, reconcile,
# worktree) -- several of those (worktree, in particular) rely on
# being ABSENT here so `_canonical_slug()` can still fold the singular
# "worktree" back to this binstub's own "worktrees" alias; adding them here
# would silently break that fold-back (found the hard way, via
# test_router_worktree_singular_folds_back).
_ALL_KNOWN_VERBS: frozenset[str] = frozenset(_LAZY_DISPATCH_TABLE.keys()) | frozenset({
    "services", "repos", "accounts", "forks", "copilot-identity", "related", "state-root",
    "coordination-readiness", "config-root", "knowledge", "git",
    "pr-watch", "pr-merge", "pr-research", "pr", "pr-sweep",
    "activity", "activity-log", "activity-prune-worker", "register-launch", "stage-update",
    "reconcile-marketplaces",
    "execution-leg", "copilot", "resolve", "handoff-trace", "identifiers",
    "killswitch", "job", "space",
})

# Complete cold-dispatch recognition set (kept separate from _ALL_KNOWN_VERBS so
# sibling-router fold-back for manual-only verbs like "worktree" is preserved).
_MANUAL_DISPATCH_VERBS: frozenset[str] = frozenset({
    "services", "repos", "identifiers", "accounts", "forks", "copilot-identity",
    "refresh-guards", "related", "state-root", "coordination-readiness",
    "config-root", "knowledge", "git", "pr-watch", "pr-merge", "pr-research",
    "pr", "worktree", "lease", "fleet", "reconcile", "delegates",
    "startup-reconcile", "terminal", "hook",
})
_RECOGNIZED_VERBS: frozenset[str] = (
    _ALL_KNOWN_VERBS
    | _MANUAL_DISPATCH_VERBS
    | frozenset({"dehydrate", "hydration", "rehydrate", "restore-mux"})
)


# A module is "cluster-free" when every `_core()`-reached name (direct, via
# a var, or via `_core_helper()`) is bound at module level BEFORE the
# deferred `_load_full_command_surface()` block, AND no function it reaches
# transitively (in __main__.py or a sibling module) touches a name bound
# only inside that block; these modules skip `_ensure_cluster_loaded()`. Regenerate/diff via
# `tests/_core_cluster_scan.py`'s `compute_cluster_free_modules()` -- never
# hand-edit, never trust static analysis alone (a regex scan shipped
# `create-pr`'s regression; this transitive class needs runtime exercise
# too -- see the effort's Journal). Adding a module requires running its
# real commands end-to-end, not just `--help`.
from .cli_cluster_free import CLUSTER_FREE_MODULES as _CLUSTER_FREE_MODULES


def _dispatch_lazy(command: str, args_list: list[str], *, commands: dict[str, Callable[[argparse.Namespace], int]] | None = None) -> int:
    """Dispatch through the shared owner with the command's original parser.

    Only the selected module is registered, not build_parser()'s eager
    surface. An explicit handler map lets an optional source embedding
    retain the same parser, dispatch table and cluster-loading behavior.
    """
    _need("_shared_dispatch_lazy")
    return _shared_dispatch_lazy(
        command, args_list,
        dispatch_table=_LAZY_DISPATCH_TABLE,
        package=__package__,
        prog="agent-worktrees",
        ensure_cluster_loaded=_ensure_cluster_loaded,
        cluster_free_modules=_CLUSTER_FREE_MODULES,
        # Prefer an already-populated COMMAND_MAP's entry when one exists
        # (real runtime never builds COMMAND_MAP for a fast-tracked command,
        # so this is normally a no-op fallthrough to the module's own
        # handler attribute -- but a caller that already loaded the full
        # surface, or a test that monkeypatches COMMAND_MAP[command] to
        # intercept dispatch, gets the override it expects instead of
        # silently bypassing it).
        command_map=commands if commands is not None else globals().get("COMMAND_MAP"),
        register_cli_modules=frozenset({"pane_lifecycle"}),
    )


# A cluster of CLI submodules cross-reference each other's helpers through `_core()` (this __main__
# module) rather than importing one another directly -- a pre-existing pattern discovered while
# implementing lazy dispatch (see the agent-cli-lazy-dispatch effort's Journal). An initial,
# narrower version of this function tried to enumerate exactly the at-risk names via static
# analysis; that missed a second calling shape (`core = _core(); ... core.attr`, not just the
# direct `_core().attr` chain) and shipped a live `AttributeError` in `create-pr` before being
# caught. Given the residual risk that yet another calling shape exists somewhere in this
# ~35-module surface, this now delegates straight to `_load_full_command_surface()` -- fully safe
# by construction (identical to every command's pre-lazy-dispatch behavior) -- rather than
# re-attempting a narrower, harder-to-fully-verify subset. This means the fast path below still
# avoids constructing the full ~110-entry argparse tree via `build_parser()`, but no longer avoids
# this module cluster's own import cost for `_LAZY_DISPATCH_TABLE` commands. Re-narrowing this
# safely (Phase 1b) needs runtime-exercised verification of every fast-tracked command, not static
# analysis alone.
_CLUSTER_LOADED = False


def _self_override(name: str, local: Callable[_P, _T]) -> Callable[_P, _T]:
    """Prefer the root module's late-bound callback over its owner default."""
    return _shared_self_override(globals(), name, local)


def _ensure_cluster_loaded() -> None:
    global _CLUSTER_LOADED
    if _CLUSTER_LOADED:
        return
    _load_full_command_surface()
    _CLUSTER_LOADED = True


_FULL_SURFACE_LOADED = False


def _load_full_command_surface() -> None:
    """Populate the compatibility surface and COMMAND_MAP once, without eager startup imports."""
    global _FULL_SURFACE_LOADED
    if _FULL_SURFACE_LOADED:
        return
    _need(*_main_lazy_exports.LAZY_NAMES)
    global COMMAND_MAP, CoordinationReadinessFailure, RevalidationResult, _CONCLUDED_STATES, _DESCRIPTOR_STYLE_BG, _ENV_BG, _GET_KEYS, _INSTRUCTION_MARKER, discover_plugin_dir
    global _PR_NAMESPACE, _PluginActivation, _RegisteredPluginTarget, _SEGMENT_STYLE, _WORKTREE_VERBS, _activate_project_for_path, _activate_project_for_worktree_id, _activate_session_binding
    global _all_tracking_dirs, _append_update_if_stale, _apply_assignment_env, _auto_clean_grace_secs, _aw_runtime_home, _background_environment, _bind_nudge_decision, _bind_nudge_should_fire
    global _browse_marketplace_plugins, _build_installer_argv, _build_list_json_payload, _capture_session_title, _claim_from_run_output, _claim_handoff_actor, _claims_add, _claims_cleanup
    global _claims_handoff, _claims_mirror_status, _claims_orphans, _claims_release, _claims_settle, _claims_show, _claims_sweep, _clarify_registration_account
    global _classify_pr_operands, _cleanup_one, _cleanup_per_item_skip_reason, _cleanup_stale_instructions, _cmd_list_stream, _cmd_update_in_plugin, _coordination_readiness_for_owner_ref, _deploy_copilot_instructions
    global _detect_upstream_branch, _effort_focus_output, _effort_orientation, _effort_storage_root, _emit_coordination_rejection, _emit_pr_reminder, _emit_remote_plan_for_env, _ensure_ado_pr_cli
    global _ensure_anchor_ledger, _ensure_status_monitor, _enumerate_launcher_shells_posix, _fast_forward_project_anchors, _filter_list_worktree, _find_installed_plugin_dir, _find_record_for_path, _find_tracking_file
    global _find_tracking_file_by_session, _find_tracking_file_exact, _follow_up_to_json, _follow_ups_add, _follow_ups_dismiss, _follow_ups_record_path, _follow_ups_resolve, _follow_ups_show
    global _gh_env_for_repo, _git_positional, _git_resolve_target, _git_usage, _heal_stale_anchor_if_self_missing, _in_ssh_session, _dispatch_assigned_tasks, _infer_active_github_slug
    global _infer_active_repo_slug, _invocation_update_context, _is_copilot_plugin_name, _journal_run_claim, _launch_profile_selection, _list_error, _list_records_for_args, _load_all_machine_keys
    global _load_remote_machines, _machine_key_for_display, _module_names, _monitor_claim_handoff_cutover, _monitor_handoff_claim_created_at, _monitor_handoff_claim_path, _monitor_handoff_claim_root
    global _monitor_handoff_claim_segment, _monitor_handoff_claim_staleness, _monitor_list_sessions, _monitor_lock_path, _monitor_mux_set, _monitor_pending_handoff_request, _monitor_read_session_state_handoff, _monitor_registry_dir
    global _monitor_reclaim_stale_handoff_cutover_claim
    global _monitor_session_state_handoff_path, _new_picker_blocked_by_ssh, _parse_follow_up_refs, _pending_handoff_predecessor_safe, _perform_remux, _picker_profile_choice, _platform_short, _plugin_managed_notice
    global _post_exit_gate, _pr_flow_profile, _pr_merge_now, _pr_merge_print_human, _pr_merge_usage, _pr_parse_repo, _pr_reminder_for, _pr_usage
    global _pr_watch_review_blocking, _pr_watch_usage, _prepare_namespaced_project_state, _print_gc_managed, _print_gc_orphans, _print_gc_shells, _proc_boot_time
    global _project_for_tracking_file, _project_update_context, _prune_stale_pivots_after_update, _read_monitor_registry, _reconcile_one_runtime, _reconcile_registered_runtimes, _reflect_assignment, _refresh_list_record, _refresh_marketplace
    global _register_session_for_monitor, _registered_plugin_targets, _related_anchor, _related_conduct, _related_config_source_anchors, _related_current_machine, _related_doctor
    global _related_lookup_anchors, _related_opt, _related_usage, _relocate_active_project_for_worktree, _remove_managed_file, _remove_managed_instruction, _remove_managed_worktree, _remove_monitor_entry
    global _render_doctor_report, _render_dropin_registry_report, _render_related_findings, _render_status_context, _render_status_segment, _repo_for_record, _require_coordination_readiness, _resolve_anchor_owner_ref
    global _resolve_base_repo, _resolve_codename_anywhere, _resolve_environment, _resolve_lease_origin, _resolve_machine_alias, _resolve_mux_worktree_id, _resolve_new, _resolve_owner_ref
    global _resolve_owner_ref_record_path, _resolve_profile, _resolve_remote_default_branch, _resolve_repo_remote, _resolve_resume, _resolve_ssh_alias, _resolve_worktree_for_read
    global _restart_status_monitor, _restore_before_resume, _revalidate_cleanup_safety, _run_backfill, _run_machine_menu, _run_new_picker, _run_picker_housekeeping, _run_reciprocal_backfill
    global _run_system_menu, _runtime_superseded, _self_entry_present, _session_role, _slot_superseded, _slugify, _spawn_detached, _spawn_status_updater
    global _start_picker_monitor_root, _status_monitor_enabled, _status_segment_json, _succession_header, _sweep_orphans_on_exit, _sync_one_record, _system_cleanup, _system_pause
    global _system_status, _system_update, _system_worktrees_browse, _tracked_pr_head_evidence, _tracked_pr_pushed_head, _try_machine_handoff, _uninstall_one_plugin_payload, _update_flags
    global _update_modules, _update_one_plugin_payload, _update_registered_plugins, _valid_monitor_session, _validate_machine_registry, _validate_profile_assignment_config, _warm_list_cache_for_active_project, _windowless_python
    global auto_clean_enabled, claims_cli, cleanup_gc_cli, cmd_accounts_dispatch, cmd_anchor_check, cmd_attribution_audit, cmd_backfill_sessions, cmd_bind_nudge
    global cmd_bind_session, cmd_claimant_liveness, cmd_claims, cmd_cleanup, cmd_codename_lookup, cmd_conclude_disposable, cmd_conclude_session, cmd_config_migrate
    global cmd_config_root_dispatch, cmd_coordination_readiness_dispatch, cmd_copilot_identity_dispatch, cmd_create, cmd_create_pr, cmd_deploy_instructions, cmd_deregister_session, cmd_dev, cmd_doctor
    global cmd_effort_focus, cmd_embody, cmd_finalize, cmd_follow_ups, cmd_gc, cmd_get, cmd_git_dispatch, cmd_git_feature_branch, cmd_picker_bootstrap, cmd_picker_paths, cmd_picker_reconcile_local
    global cmd_git_merge_to_feature, cmd_git_sync, cmd_handoff_cutover, cmd_handoff_trace, cmd_handoffs_check, cmd_handoff_cutover_trigger, cmd_head_session, cmd_history_digest, cmd_hygiene
    global cmd_install, cmd_install_status, cmd_installer_readiness, cmd_knowledge_dispatch, cmd_link_succession, cmd_list, cmd_list_sessions, cmd_machine_context, cmd_repair_stale_anchor
    global cmd_mark_complete, cmd_note_handoff, cmd_cancel_handoff, cmd_picker, cmd_post_exit, cmd_pr_complete, cmd_pr_dispatch, cmd_pr_merge_dispatch, cmd_pr_nudge, cmd_pr_ready
    global cmd_pr_abandon, cmd_pr_reconcile_creation
    global cmd_pr_diff, cmd_pr_comment, cmd_pr_review
    global cmd_pr_research_dispatch, cmd_pr_status, cmd_pr_watch_dispatch, cmd_pre_launch, cmd_push_changes, cmd_reap_sessions, cmd_reap_shells
    global cmd_recent_messages, cmd_reclaim, cmd_reconcile_binstubs, cmd_reconcile_marketplaces, cmd_reconcile_plugins, cmd_reconcile_sessions, cmd_register, cmd_register_project_entry
    global cmd_register_session, cmd_related_dispatch, cmd_remove_system, cmd_remux, cmd_repair, cmd_repos_dispatch, cmd_restart, cmd_run
    global cmd_services_dispatch, cmd_session_binding, cmd_session_lifecycle, cmd_session_lineage, cmd_session_lock, cmd_session_recovery, cmd_session_role
    global cmd_session_tail
    global cmd_session_transcript, cmd_set_pr, cmd_state_root_dispatch, cmd_status, cmd_status_context, cmd_status_monitor, cmd_status_monitor_restart, cmd_status_monitor_reap_stale, cmd_status_segment, cmd_sweep_finished_sessions, cmd_sweep_managed
    global cmd_status_updater, cmd_sync, cmd_uninstall, cmd_uninstall_plugins, cmd_update, cmd_validate, cmd_worktree_dispatch
    global cmd_worktree_lineage, cmd_worktree_status_bundle, context_cli, copilot_cli, copilot_identity_cli, finalize_cli, finalize_one, follow_ups_cli, git_cli
    global handoff_cli, handoff_diagnostics, handoff_successor_repair_cli, installation_cli, list_cli, maintenance_cli, doctor_render, picker_profiles_cli, plan_pre_launch, pr_cli
    global pr_state_cli, reap_cli, reap_orphan_launcher_shells, reclaim_cli, reclaim_one, related_cli, repos_cli, resolve_cli
    global identifier_blocklist_cli, repository_setup
    global resource_producer_cli
    global resolve_launch_cli, resolve_machine_cli, resolve_picker_cli, resolve_system_cli, services_cli, session_binding_cli, session_inspection_cli, session_metadata_cli
    global historical_daemons_cli
    global session_tracking_cli, status_bar_cli, status_cli, status_monitor_cli, status_monitor_reap_stale, status_monitor_runtime, status_updater_cli, sweep_finished_session_worktrees
    global sweep_managed_worktrees
    global sync_one, terminal_conclusion, update_cli, worktree_ops_cli, cmd_resolve_handoff_successor, handoff_cancel_cli
    from . import (
        claims_cli, plugin_preparation,
        repository_setup,
        cleanup_gc_cli,
        context_cli,
        copilot_cli,
        copilot_identity_cli,
        finalize_cli,
        follow_ups_cli,
        git_cli,
        handoff_cancel_cli,
        handoff_cli,
        handoff_diagnostics,
        handoff_successor_repair_cli,
        installation_cli,
        list_cli,
        maintenance_cli,
        doctor_render,
        picker_profiles_cli,
        picker_reconcile_cli,
        pr_cli,
        pr_state_cli,
        reap_cli,
        reclaim_cli,
        related_cli,
        resource_producer_cli,
        resolve_cli,
        resolve_launch_cli,
        resolve_machine_cli,
        resolve_picker_cli,
        resolve_system_cli,
        repos_cli,
        identifier_blocklist_cli,
        session_binding_cli,
        session_inspection_cli,
        services_cli,
        session_metadata_cli,
        session_tracking_cli,
        status_bar_cli,
        status_cli,
        status_monitor_cli,
        historical_daemons_cli,
        status_monitor_reap_stale,
        status_monitor_runtime,
        status_updater_cli,
        update_cli,
        worktree_ops_cli,
    )

    from .pr_cli import (
        _infer_active_repo_slug, _infer_active_github_slug, _pr_watch_usage, _pr_parse_repo,
        _tracked_pr_head_evidence, _tracked_pr_pushed_head, _classify_pr_operands,
        _pr_watch_review_blocking, cmd_pr_watch_dispatch, _PR_NAMESPACE, _pr_usage,
        cmd_pr_research_dispatch, cmd_pr_dispatch,
    )
    _pr_merge_usage = getattr(pr_cli, "_pr_merge_usage")
    _pr_merge_print_human = getattr(pr_cli, "_pr_merge_print_human")
    _pr_merge_now = getattr(pr_cli, "_pr_merge_now")
    cmd_pr_merge_dispatch = getattr(pr_cli, "cmd_pr_merge_dispatch")
    from .context_cli import (
        _resolve_lease_origin, _pr_reminder_for, _emit_pr_reminder, cmd_deploy_instructions,
        cmd_machine_context, cmd_get, cmd_picker_bootstrap,
    )
    _GET_KEYS = getattr(context_cli, "_GET_KEYS")
    cmd_picker_paths, cmd_picker_reconcile_local = context_cli.cmd_picker_paths, picker_reconcile_cli.cmd_picker_reconcile_local
    from .context_cli import (
        cmd_repair_stale_anchor, cmd_install_status, cmd_installer_readiness, cmd_reconcile_marketplaces,
        cmd_state_root_dispatch, cmd_coordination_readiness_dispatch, cmd_config_root_dispatch,
        cmd_knowledge_dispatch,
    )
    from .services_cli import (
        _resolve_environment, _WORKTREE_VERBS, _is_copilot_plugin_name, _plugin_managed_notice,
        cmd_worktree_dispatch, cmd_services_dispatch,
    )
    from .tracking import _repo_for_record
    from .repos_cli import _clarify_registration_account, cmd_repos_dispatch, cmd_accounts_dispatch
    from .copilot_identity_cli import cmd_copilot_identity_dispatch
    from .related_cli import (
        _related_usage, _related_opt, _related_anchor, _related_current_machine,
        _related_config_source_anchors, _related_lookup_anchors, _related_doctor, _render_related_findings,
        _related_conduct, cmd_related_dispatch,
    )
    from .session_tracking_cli import (
        _all_tracking_dirs, _find_tracking_file, _find_tracking_file_exact, _find_tracking_file_by_session,
        _project_for_tracking_file, _relocate_active_project_for_worktree, cmd_list_sessions,
        cmd_head_session, cmd_worktree_lineage, cmd_worktree_status_bundle, cmd_conclude_session,
        cmd_conclude_disposable, cmd_link_succession, cmd_session_transcript, cmd_session_tail,
        cmd_recent_messages,
    )
    from .handoff_successor_repair_cli import cmd_resolve_handoff_successor
    from . import terminal_conclusion
    from .session_metadata_cli import (
        _resolve_worktree_for_read, _session_role, _CONCLUDED_STATES, _pending_handoff_predecessor_safe,
        _succession_header, _effort_orientation, cmd_session_role, cmd_history_digest, _effort_focus_output,
        _effort_storage_root, cmd_effort_focus, cmd_claimant_liveness, cmd_codename_lookup, cmd_session_lock,
    )
    from .session_binding_cli import (
        _activate_session_binding, _bind_nudge_should_fire, _bind_nudge_decision, cmd_register_session,
        cmd_deregister_session, cmd_bind_session, cmd_bind_nudge, cmd_note_handoff,
    )
    _capture_session_title = getattr(session_binding_cli, "_capture_session_title")
    from .handoff_cancel_cli import cmd_cancel_handoff
    from .session_inspection_cli import (
        cmd_session_lifecycle, cmd_session_binding, cmd_session_recovery, cmd_session_lineage,
    )
    from .pr_config import _resolve_repo_remote, _pr_flow_profile
    from .finalize_cli import (
        _sweep_orphans_on_exit, _post_exit_gate, cmd_post_exit, cmd_finalize, cmd_push_changes, cmd_create_pr,
        cmd_attribution_audit, cmd_mark_complete,
    )
    from .pr_state_cli import (
        cmd_set_pr, cmd_pr_ready, cmd_pr_status, cmd_pr_nudge, cmd_pr_complete, cmd_pr_abandon, cmd_pr_reconcile_creation, cmd_pr_diff,
        cmd_pr_comment, cmd_pr_review,
    )
    from .status_cli import cmd_status
    from .status_monitor_cli import cmd_status_monitor
    from .status_bar_cli import (
        _SEGMENT_STYLE, _DESCRIPTOR_STYLE_BG, _find_record_for_path, _resolve_remote_default_branch,
        _detect_upstream_branch, _render_status_segment, _status_segment_json, cmd_status_segment,
        _platform_short, _ENV_BG, _resolve_machine_alias, _render_status_context, cmd_status_context,
    )
    from .status_updater_cli import (
        _activate_project_for_path, _resolve_mux_worktree_id, _activate_project_for_worktree_id,
        _slot_superseded, _runtime_superseded, _background_environment, _spawn_status_updater,
        cmd_status_updater,
    )
    from .status_monitor_runtime import (
        _status_monitor_enabled, _aw_runtime_home, _monitor_lock_path, _monitor_registry_dir,
        _monitor_handoff_claim_root,
    )
    _monitor_handoff_claim_stale_seconds = (
        status_monitor_runtime._monitor_handoff_claim_stale_seconds
    )
    from .status_monitor_runtime import (
        _monitor_handoff_claim_segment, _monitor_handoff_claim_path, _monitor_handoff_claim_created_at,
        _monitor_handoff_claim_staleness,
    )
    _monitor_publish_handoff_cutover_claim = (
        status_monitor_runtime._monitor_publish_handoff_cutover_claim
    )
    from .status_monitor_runtime import (
        _monitor_reclaim_stale_handoff_cutover_claim, _monitor_claim_handoff_cutover, _valid_monitor_session,
        _register_session_for_monitor, _read_monitor_registry, _remove_monitor_entry, _windowless_python,
        _spawn_detached, _ensure_status_monitor, _restart_status_monitor, cmd_status_monitor_restart,
    )
    from .status_monitor_reap_stale import cmd_status_monitor_reap_stale
    from .status_monitor_runtime import (
        cmd_reconcile_sessions, _monitor_mux_set, _monitor_list_sessions, _monitor_session_state_handoff_path,
        _monitor_read_session_state_handoff, _monitor_pending_handoff_request,
    )
    from .resolve_machine_cli import (
        _load_remote_machines, _try_machine_handoff, _load_all_machine_keys, _new_picker_blocked_by_ssh,
        _in_ssh_session, _emit_remote_plan_for_env, _resolve_ssh_alias, _machine_key_for_display,
    )
    from .resolve_launch_cli import (
        _resolve_profile, _picker_profile_choice, _validate_profile_assignment_config,
        _launch_profile_selection, _apply_assignment_env, _reflect_assignment, _resolve_base_repo,
        _resolve_resume, _resolve_new,
    )
    from .resolve_picker_cli import (
        _run_picker_housekeeping, _run_new_picker, _start_picker_monitor_root, _run_machine_menu,
    )
    from .resolve_system_cli import (
        _run_system_menu, _system_cleanup, _system_update, _system_status, _system_pause,
        _system_worktrees_browse,
    )
    from .list_cli import (
        _cmd_list_stream, _list_records_for_args, _filter_list_worktree, _refresh_list_record, _list_error,
        _build_list_json_payload, _warm_list_cache_for_active_project, cmd_list,
    )
    from .claims_cli import (
        _dispatch_assigned_tasks, _claim_handoff_actor, _require_coordination_readiness,
        _emit_coordination_rejection, CoordinationReadinessFailure, _coordination_readiness_for_owner_ref,
        _claims_handoff, _resolve_owner_ref_record_path, _claims_add, _claims_mirror_status, _claims_release,
        _claims_settle, _claims_sweep, _claims_cleanup, _claims_orphans, _claims_show, cmd_claims,
    )
    from .follow_ups_cli import (
        _parse_follow_up_refs, _follow_up_to_json, _follow_ups_record_path, _follow_ups_show, _follow_ups_add,
        _follow_ups_resolve, _follow_ups_dismiss, cmd_follow_ups,
    )
    discover_plugin_dir = _discover_plugin_dir  # noqa: F841 -- compatibility re-export
    from .handoff_cli import (
        cmd_handoff_cutover, _restore_before_resume, _resolve_codename_anywhere, cmd_embody,
    )
    cmd_copilot = copilot_cli.cmd_copilot
    from .handoff_cli import cmd_handoffs_check, cmd_handoff_cutover_trigger
    from .reap_cli import (
        _enumerate_launcher_shells_posix, _proc_boot_time, reap_orphan_launcher_shells, cmd_reap_shells,
        _remove_managed_worktree, sweep_managed_worktrees, auto_clean_enabled, _auto_clean_grace_secs,
        sweep_finished_session_worktrees, cmd_reap_sessions,
    )
    from .worktree_ops_cli import (
        _slugify, cmd_remove_system, cmd_create, _resolve_owner_ref, _resolve_anchor_owner_ref,
        _claim_from_run_output, _ensure_anchor_ledger, _journal_run_claim, cmd_run, _sync_one_record,
        sync_one, finalize_one, cmd_sync,
    )
    from .reclaim_cli import cmd_reclaim, _perform_remux, cmd_remux, reclaim_one, cmd_restart
    from .cleanup_gc_cli import (
        _cleanup_one, _cleanup_per_item_skip_reason, RevalidationResult, _revalidate_cleanup_safety,
        cmd_cleanup, _print_gc_orphans, _print_gc_managed, _print_gc_shells, cmd_gc,
        cmd_sweep_finished_sessions, cmd_sweep_managed,
    )
    from .picker_profiles_cli import cmd_picker, cmd_validate, cmd_repair
    from .maintenance_cli import (
        cmd_hygiene, cmd_dev, _run_reciprocal_backfill, _run_backfill, cmd_backfill_sessions, cmd_doctor,
        _render_doctor_report,
    )
    from .doctor_render import render_dropin_registry_report as _render_dropin_registry_report
    from .maintenance_cli import (
        cmd_reconcile_binstubs, cmd_register_project_entry, cmd_anchor_check, cmd_config_migrate,
    )
    from .installation_cli import (
        _validate_machine_registry, _INSTRUCTION_MARKER, _remove_managed_file,
        _remove_managed_instruction, _gh_env_for_repo, _deploy_copilot_instructions,
        _cleanup_stale_instructions, _ensure_ado_pr_cli, cmd_install, cmd_register, cmd_uninstall,
    )
    _prepare_namespaced_project_state = getattr(installation_cli, "_prepare_namespaced_project_state")
    from .update_cli import (
        cmd_update, _update_flags, _cmd_update_in_plugin, _project_update_context, _invocation_update_context,
        _refresh_marketplace, _browse_marketplace_plugins, _uninstall_one_plugin_payload,
        _update_one_plugin_payload, _PluginActivation, _RegisteredPluginTarget, _update_registered_plugins,
        _registered_plugin_targets, _module_names, _reconcile_registered_runtimes, _reconcile_one_runtime,
        _fast_forward_project_anchors, _prune_stale_pivots_after_update, _self_entry_present,
        _heal_stale_anchor_if_self_missing, _update_modules, _find_installed_plugin_dir, plan_pre_launch,
        cmd_pre_launch, _build_installer_argv, _append_update_if_stale, cmd_reconcile_plugins,
        cmd_uninstall_plugins,
    )
    from .git_cli import (
        _git_usage, _git_resolve_target, _git_positional, cmd_git_sync, cmd_git_feature_branch,
        cmd_git_merge_to_feature, cmd_git_dispatch,
    )
    socket = _socket  # noqa: F841 -- compatibility re-export
    svc = _svc  # noqa: F841 -- compatibility re-export

    def cmd_handoff_trace(args: argparse.Namespace) -> int:
        return handoff_diagnostics.cmd_handoff_trace(
            args, json_output=output._json_output, json_error=output._json_error
        )
    from .record_cli import cmd_record
    from .launch_attempt_inspection import cmd_launch_attempts

    from . import update_launch_cli

    from .session_observations_cli import cmd_session_attention, cmd_session_observations
    from . import agenda_cli, checkout_hydration_cli, handoff_head_observation, launch_seed_clear, owner_observation_cli, worktree_data_cli
    COMMAND_MAP = {
        **dict.fromkeys(("dehydrate", "rehydrate", "hydration"), checkout_hydration_cli.cmd_hydration),
        "worktree-data-read": worktree_data_cli.cmd_worktree_data,
        "worktree-data-allocate": worktree_data_cli.cmd_worktree_data,
        "worktree-observations": owner_observation_cli.cmd_observations,
        "worktree-observation-history": owner_observation_cli.cmd_observations,
        "agenda-publish": agenda_cli.cmd_agenda,
        "agenda-read": agenda_cli.cmd_agenda,
        "agenda-feed": agenda_cli.cmd_agenda,
        "launch-attempts": cmd_launch_attempts,
        "resolve": cmd_resolve,
        "execution-leg": cmd_execution_leg,
        "post-exit": cmd_post_exit,
        "session-lock": cmd_session_lock,
        "finalize": cmd_finalize,
        "push-changes": cmd_push_changes,
        "create-pr": cmd_create_pr,
        "pr-publication-labels": finalize_cli.cmd_publication_labels,
        **cast(Callable[[], dict[str, Callable[[argparse.Namespace], int]]], pr_author_commands.handlers)(),
        "pr-create": cmd_create_pr,  # pr-* family alias (also rewritten pre-argparse)
        "attribution-audit": cmd_attribution_audit,
        "attribution-prepare": __import__(f"{__package__}.attribution_prepare_cli", fromlist=["cmd_attribution_prepare"]).cmd_attribution_prepare,
        "identity-github": __import__(f"{__package__}.identity_github_cli", fromlist=["cmd_identity_github"]).cmd_identity_github,
        "identity-vault": __import__(f"{__package__}.identity_vault_cli", fromlist=["cmd_identity_vault"]).cmd_identity_vault,
        "set-pr": cmd_set_pr,
        "pr-ready": cmd_pr_ready,
        "pr-status": cmd_pr_status,
        "pr-nudge": cmd_pr_nudge,
        "pr-complete": cmd_pr_complete,
        "pr-abandon": cmd_pr_abandon, "pr-reconcile-creation": cmd_pr_reconcile_creation,
        "pr-diff": cmd_pr_diff,
        "pr-comment": cmd_pr_comment,
        "pr-review": cmd_pr_review,
        "mark-complete": cmd_mark_complete,
        "status": cmd_status,
        "effort-focus": cmd_effort_focus,
        "status-segment": cmd_status_segment,
        "status-context": cmd_status_context,
        "status-updater": cmd_status_updater,
        "status-monitor": cmd_status_monitor,
        "status-monitor-cleanup": historical_daemons_cli.cmd_status_monitor_cleanup,
        "reconcile-sessions": cmd_reconcile_sessions,
        "status-monitor-restart": cmd_status_monitor_restart,
        "status-monitor-reap-stale": cmd_status_monitor_reap_stale,
        "pane-create": pane_lifecycle.cmd_pane_create,
        "pane-terminate": pane_lifecycle.cmd_pane_terminate,
        "handoff-cutover": cmd_handoff_cutover,
        "handoff-trace": cmd_handoff_trace,
        "handoffs-check": cmd_handoffs_check,
        "handoff-cutover-trigger": cmd_handoff_cutover_trigger,
        "embody": cmd_embody,
        "bridge-seed-settle": handoff_cli.cmd_bridge_seed_settle,
        "launch-seed-clear": launch_seed_clear.clear_launch_seed,
        "copilot": cmd_copilot,
        "list": cmd_list,
        "claims": cmd_claims,
        "resource-producer": resource_producer_cli.cmd_resource_producer,
        "resource-relationship": resource_producer_cli.cmd_resource_relationship,
        "worktree-allocation": resource_producer_cli.cmd_worktree_allocation,
        "worktree-allocation-receive": resource_producer_cli.cmd_worktree_allocation_receive,
        "follow-ups": cmd_follow_ups,
        "closeout-plan": __import__("agent_worktrees.closeout_plan_cli", fromlist=["cmd_closeout_plan"]).cmd_closeout_plan,
        "claimant-liveness": cmd_claimant_liveness,
        "codename-lookup": cmd_codename_lookup,
        "create": cmd_create,
        "move": worktree_ops_cli.cmd_move,
        "run": cmd_run,
        "remove-system": cmd_remove_system,
        "cleanup": cmd_cleanup,
        "gc": cmd_gc,
        "reap-sessions": cmd_reap_sessions,
        "reap-shells": cmd_reap_shells, "sweep-finished-sessions": cmd_sweep_finished_sessions, "sweep-managed": cmd_sweep_managed,
        "reclaim": cmd_reclaim,
        "remux": cmd_remux, "restore-mux": lambda a: __import__(f"{__package__}.reclaim_cli", fromlist=["cmd_restore_mux"]).cmd_restore_mux(a), "end-session": lambda a: __import__(f"{__package__}.session_end", fromlist=["cmd_end_session"]).cmd_end_session(a),
        "restart": cmd_restart,
        "sync": cmd_sync,
        "repair": cmd_repair,
        "resolve-handoff-successor": cmd_resolve_handoff_successor,
        "picker": cmd_picker,
        "validate": cmd_validate,
        "config-migrate": cmd_config_migrate,
        "install": cmd_install,
        "dev-status": installation_cli.cmd_dev_status,
        "dev-release": installation_cli.cmd_dev_release,
        "register": cmd_register,
        "unregister": installation_cli.cmd_unregister,
        "uninstall": cmd_uninstall,
        "update": update_cli.cmd_update_request,
        "install-status": cmd_install_status,
        "installer-readiness": cmd_installer_readiness,
        "deploy-instructions": cmd_deploy_instructions,
        "machine-context": cmd_machine_context,
        "get": cmd_get,
        "picker-bootstrap": cmd_picker_bootstrap,
        "picker-paths": cmd_picker_paths,
        "picker-reconcile-local": cmd_picker_reconcile_local,
        "pre-launch": cmd_pre_launch, "prepare-plugin-payloads": plugin_preparation.command,
        "trust-repository-configuration": repository_setup.cmd_trust_configuration,
        "launch-update": update_launch_cli.cmd_launch_update,
        "repair-stale-anchor": cmd_repair_stale_anchor,
        "stage-update": update_cli.cmd_stage_request,
        "reconcile-marketplaces": cmd_reconcile_marketplaces, "deploy-lease": lambda a: __import__(f"{__package__}.deploy_lease", fromlist=["cmd_deploy_lease"]).cmd_deploy_lease(a), "refresh-promoted-overlays": lambda a: __import__(f"{__package__}.promoted_footprint_overlay", fromlist=["cmd_refresh_promoted_overlays"]).cmd_refresh_promoted_overlays(a),
        "reconcile-plugins": update_cli.cmd_reconcile_request,
        "uninstall-plugins": cmd_uninstall_plugins,
        "reconcile-binstubs": cmd_reconcile_binstubs,
        "register-project-entry": cmd_register_project_entry,
        "dev": cmd_dev,
        "register-session": cmd_register_session,
        "session-lifecycle": cmd_session_lifecycle,
        "deregister-session": cmd_deregister_session,
        "session-binding": cmd_session_binding,
        "session-recovery": cmd_session_recovery,
        "session-lineage": cmd_session_lineage,
        "bind-session": cmd_bind_session,
        "bind-nudge": cmd_bind_nudge,
        "history-digest": cmd_history_digest,
        "note-handoff": cmd_note_handoff,
        "cancel-handoff": cmd_cancel_handoff,
        "session-role": cmd_session_role,
        "backfill-sessions": cmd_backfill_sessions,
        "doctor": cmd_doctor,
        "hygiene": cmd_hygiene,
        "python-cache": __import__(f"{__package__}.python_cache_prune", fromlist=["cmd_python_cache"]).cmd_python_cache,
        "list-sessions": cmd_list_sessions,
        "handoff-head-observation": handoff_head_observation.cmd_observation,
        "head-session": cmd_head_session,
        "record": cmd_record,
        "worktree-lineage": cmd_worktree_lineage,
        "worktree-status-bundle": cmd_worktree_status_bundle,
        "worktree-status-audit": cmd_worktree_status_audit,
        "conclude-session": cmd_conclude_session,
        "conclude-disposable": cmd_conclude_disposable,
        "link-succession": cmd_link_succession,
        "session-transcript": cmd_session_transcript,
        "session-tail": cmd_session_tail,
        "session-observations": cmd_session_observations,
        "session-attention": cmd_session_attention,
        "recent-messages": cmd_recent_messages,
        "anchor-check": cmd_anchor_check,
        "activity": activity.cmd_activity,
        "activity-log": activity.cmd_activity_log,
        "activity-prune-worker": activity.cmd_activity_prune_worker,
        "register-launch": launch_registry.cmd_register_launch,
    }
    _FULL_SURFACE_LOADED = True


def _print_boot_provenance() -> None:
    """Print extended boot provenance checks for migration verification."""
    _need("cfg", "platform")
    home = Path.home()
    install = cfg.install_dir()
    checks: list[tuple[str, bool, str]] = []

    # 1. Runtime package identity
    pkg_dir = install / "lib" / "agent_worktrees"
    has_new = pkg_dir.is_dir()
    checks.append(
        (
            "runtime",
            has_new,
            f"agent_worktrees at {pkg_dir}" if has_new else "agent_worktrees package NOT FOUND",
        )
    )

    # 2. Old worktree_manager remnants
    old_pkg = install / "lib" / "worktree_manager"
    old_venv = install / ".venv"
    old_venv_pkg: Path | None
    if platform.system() == "Windows":
        old_venv_pkg = old_venv / "Lib" / "site-packages" / "worktree_manager"
    else:
        # Find the python version dir dynamically
        old_venv_pkg = None
        sp = old_venv / "lib"
        if sp.is_dir():
            for child in sp.iterdir():
                cand = child / "site-packages" / "worktree_manager"
                if cand.is_dir():
                    old_venv_pkg = cand
                    break
        if old_venv_pkg is None:
            old_venv_pkg = old_venv / "lib" / "python3" / "site-packages" / "worktree_manager"
    has_old = old_pkg.is_dir() or old_venv_pkg.is_dir()
    checks.append(
        (
            "no-legacy-pkg",
            not has_old,
            "no worktree_manager remnants"
            if not has_old
            else f"OLD package found: {old_pkg if old_pkg.is_dir() else old_venv_pkg}",
        )
    )

    # 3. Plugin hook wired
    hook_found = False
    plugins_root = cfg.copilot_home(fallback_home=home) / "installed-plugins"
    if plugins_root.is_dir():
        for hooks_json in plugins_root.rglob("hooks.json"):
            try:
                data = json.loads(hooks_json.read_text(encoding="utf-8"))
                hooks = data.get("hooks", {})
                session_hooks = hooks.get("sessionStart", [])
                if isinstance(session_hooks, list):
                    for hook in session_hooks:
                        if not isinstance(hook, dict):
                            continue
                        cmd = (hook.get("powershell") or "") + (hook.get("bash") or "")
                        if "hook_client.py" in cmd or "write-session-guidance" in cmd:
                            hook_found = True
                            break
            except Exception:
                pass
    checks.append(
        (
            "session-hook",
            hook_found,
            "sessionStart hook wired"
            if hook_found
            else "sessionStart hook NOT FOUND",
        )
    )

    # 4. Binstub resolution
    binstub_ok = False
    binstub_detail = "not found"
    project = cfg.project_name()
    if platform.system() == "Windows":
        binstub = home / ".local" / "bin" / f"{project}.cmd"
    else:
        binstub = home / ".local" / "bin" / project
    if binstub.is_file():
        content = binstub.read_text(errors="replace")
        if "agent_worktrees" in content or "agent-worktrees" in content:
            binstub_ok = True
            binstub_detail = f"routes through agent-worktrees ({binstub})"
        elif "worktree_manager" in content:
            binstub_detail = f"STILL routes through worktree_manager ({binstub})"
        else:
            binstub_detail = f"unknown routing ({binstub})"
    checks.append(("binstub", binstub_ok, binstub_detail))

    # 5. Deploy manifest consistency
    manifest_path = install / "deploy-manifest.json"
    manifest_ok = False
    manifest_detail = "not found"
    if manifest_path.is_file():
        try:
            m = json.loads(manifest_path.read_text())
            m_commit = ((m.get("source") or {}).get("commit") or m.get("commit") or "")[:10]
            try:
                from ._build_info import BUILD_INFO

                b_commit = (BUILD_INFO.get("commit") or "")[:10]
            except ImportError:
                b_commit = ""
            if m_commit and b_commit and m_commit == b_commit:
                manifest_ok = True
                manifest_detail = f"manifest commit {m_commit} matches build info"
            elif m_commit and b_commit:
                manifest_detail = f"MISMATCH: manifest={m_commit} build={b_commit}"
            else:
                manifest_ok = True
                manifest_detail = f"commit {m_commit or '?'}"
        except Exception as exc:
            manifest_detail = f"parse error: {exc}"
    checks.append(("manifest", manifest_ok, manifest_detail))

    # Print results
    print("")
    all_ok = True
    for name, ok, detail in checks:
        status = "[OK]" if ok else "[FAIL]"
        if not ok:
            all_ok = False
        print(f"  {status:6s} {name}: {detail}")
    print("")
    status = "PASS" if all_ok else "FAIL"
    detail = "verified" if all_ok else "has issues"
    print(f"  {status}: boot provenance {detail}")


# front-door invocation routing is componentized into front_door_cli.py.

# ═══════════════════════════════════════════════════════════════════════════
# git -- collaboration primitives (sync / feature-branch / merge-to-feature)
# ═══════════════════════════════════════════════════════════════════════════


# git collaboration surfaces are componentized into git_cli.py.

def _is_expected_cli_error(exc: BaseException) -> bool:
    if isinstance(exc, (FileNotFoundError, ValueError)):
        return True
    _need("inst", "codename_tracking")
    return isinstance(
        exc,
        (inst.BinstubOwnershipError, codename_tracking.CodenameAttributionPolicyError),
    )


def main(argv: list[str] | None = None, *, publication: Publication | None = None) -> int:
    global _INVOCATION_CWD
    try:
        _INVOCATION_CWD = Path.cwd()
    except OSError:
        _INVOCATION_CWD = None

    output.ensure_utf8_stdio()
    args_list = argv if argv is not None else sys.argv[1:]
    if publication is not None:
        from .pr_selected_publication import dispatch
        return dispatch(args_list, publication)

    if args_list and args_list[0] in {"__source-setup", "__source-start"}:
        parser = argparse.ArgumentParser(allow_abbrev=False)
        parser.parse_args(args_list[1:])
        if args_list[0] == "__source-setup":
            _need("inst")
            return inst.setup_application()
        from .runtime_deployment import start_published_application

        return start_published_application()

    # Policy inspection must not resolve/adopt a project or prepare runtime state.
    _need("front_door_cli")
    policy_args = front_door_cli.policy_invocation(args_list)
    if policy_args is not None:
        from . import agent_policy

        return agent_policy.main(policy_args[0], project=policy_args[1])

    # ── Raw pre-dispatch ──────────────────────────────────────────────
    # Handle compatibility aliases and the default "launch" action
    # BEFORE argparse, which can't represent both CLI and launch modes.

    # Strip `agent-worktrees` prefix (SSH compat:
    #   `<project> agent-worktrees cleanup` → `cleanup`)
    if args_list and args_list[0] == "agent-worktrees":
        args_list = args_list[1:]

    from . import cli_relearn

    # ── Resolve the active project + assumed CWD (git-like) ──────────────
    # Context is discovered from the current directory, or an explicit
    # --project (which means "assume CWD is that project's anchor repo").
    # Ambient $WORKTREE_PROJECT / $WORKTREE_ID are NOT trusted for identity --
    # resolution is a pure function of where you are, not inherited session env.
    _need(
        "_extract_project_flag", "_worktrees_verbs", "_canonical_slug",
        "_guard_project_scope", "_resolve_active_project",
        "_cwd_is_inside_project", "_is_no_project_invocation",
    )
    args_list, _proj = _extract_project_flag(args_list)

    # ── `<repo> <slug>` command-surface router ───────────────────────────
    # A leading token naming a routable sibling plugin (the routable set is
    # DERIVED: the curated core set ∪ installed agent-<slug> binstubs, excluding
    # real worktrees verbs) is a plugin namespace: `<repo> <slug> …` →
    # `agent-<slug> …`. Singular/plural variants are tolerated (`<repo> codespace`
    # == `<repo> codespaces`). The resolved project is threaded to
    # `_route_to_sibling_plugin` for any slug that might need it -- either
    # forwarded as `--project <repo>` for the sibling to consume itself
    # (`_PROJECT_ARG_SLUGS`), or, for a specific verb of a slug that must not
    # reach upward to resolve it itself, resolved+chdir'd by the router on the
    # child's behalf (`_PROJECT_CHDIR_VERBS`; the per-verb decision is made
    # inside `_route_to_sibling_plugin`, not here). Every other slug/verb
    # combination routes as a cwd-preserving alias. `worktrees` (and
    # `worktree`) folds back into this binstub. See the command-surface
    # effort.
    if args_list:
        _canon = None if args_list[0] in _worktrees_verbs() else _canonical_slug(args_list[0])
        if _canon == "worktrees":
            args_list = args_list[1:]
        elif _canon is not None:
            _need("_PROJECT_ARG_SLUGS", "_PROJECT_CHDIR_VERBS", "_route_to_sibling_plugin")
            _sib_project = (
                _proj if _canon in _PROJECT_ARG_SLUGS or _canon in _PROJECT_CHDIR_VERBS
                else None
            )
            return _route_to_sibling_plugin(_canon, _sib_project, args_list[1:])

    args_list, _force_tty = cli_relearn.consume_force_tty(args_list)
    args_list = cli_relearn.apply_migration_map(args_list)

    # --project has no effect on a machine-global verb (repos/accounts/picker/
    # --version/--help). Softly note a likely-mistaken explicit one (only when it
    # names an unregistered project) -- never bounce, and never require any
    # binstub/env cooperation, so older deployed binstubs keep working. Runs
    # after the sibling router (siblings return above).
    _guard_project_scope(_proj, args_list[0] if args_list else None)

    try:
        resolve_invocation_project: Callable[[
            list[str], str | None, Callable[[str | None], tuple[str | None, Path | None]],
            Callable[[Path], bool], Callable[[list[str]], bool],
        ], bool] = front_door_cli.resolve_invocation_project
        has_project = resolve_invocation_project(
            args_list, _proj, _resolve_active_project, _cwd_is_inside_project,
            _is_no_project_invocation,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        return front_door_cli.project_resolution_failure(args_list, exc)

    # No args -> human-facing Picker/Manager front door (guarded against
    # headless/agent-session TUI hangs per #2670 and #16260).
    if not args_list:
        _need("dispatch_bare_invocation", "_is_noninteractive_invocation", "_is_headless_project")
        return cli_relearn.run_bare_front_door(
            has_project,
            dispatch_bare_invocation,
            force_tty=_force_tty,
            is_noninteractive=_is_noninteractive_invocation,
            is_headless=_is_headless_project,
        )

    if (_orch_rc := cli_relearn.dispatch_orchestration_verb(args_list)) is not None:
        return _orch_rc

    # A project-requiring subcommand without any project context → balk
    # helpfully instead of raising a bare RuntimeError deep in load_config.
    if not has_project and not _is_no_project_invocation(args_list):
        unavailable = front_door_cli.unavailable_project_response(args_list, "no registered invocation project")
        if unavailable is not None:
            return unavailable
        if args_list[0] == "record":
            return _dispatch_lazy("record", args_list)
        _need("cmd_help_unrouted")
        return cmd_help_unrouted(requested=args_list[0])

    from . import pr_deprecation
    pr_deprecation.maybe_warn(args_list)

    if args_list[0] == "pr-sweep":
        from .pr_sweep_cli import run_pr_sweep
        return run_pr_sweep(args_list[1:])
    # --version / -V → print version + build info + boot provenance
    if args_list[0] in ("--version", "-V"):
        from .identity_read_entry import _run_version

        _run_version()
        if len(args_list) > 1 and args_list[1] in ("--source", "--check"):
            _print_boot_provenance()

        return 0

    # --help / -h → show argparse help (not launch fallthrough)
    if args_list[0] in ("--help", "-h"):
        parser = build_parser()
        parser.print_help()
        print("One-shot: pr-sweep <repo> --fleet --json")
        print("Guard facts: refresh-guards [--repo PATH] [--json]")
        print("Fleet inventory (selected project only): fleet [--json] [--timeout N] [--tracking-status S] [--all]")
        return 0

    # Fast path (checked before manual-dispatch verbs + the blanket
    # _ensure_cluster_loaded() call below, Phase 1b): import only the
    # module owning this subcommand instead of the full eager surface, so a
    # _CLUSTER_FREE_MODULES command (see _dispatch_lazy()) skips that cost.
    if args_list[0] in _LAZY_DISPATCH_TABLE:
        try:
            return _dispatch_lazy(args_list[0], args_list)
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130
        except Exception as e:
            if not _is_expected_cli_error(e):
                raise
            output.err(str(e))
            return 1

    # Fast-reject unrecognized bare-word subcommands before loading the full
    # CLI cluster (~290 modules), while preserving monkeypatched COMMAND_MAP entries.
    loaded_command_map = globals().get("COMMAND_MAP")
    if (
        not args_list[0].startswith("-")
        and args_list[0] not in _RECOGNIZED_VERBS
        and (loaded_command_map is None or args_list[0] not in loaded_command_map)
    ):
        return cli_relearn.render_unknown_subcommand(
            args_list[0], args_list[1:], list(_ALL_KNOWN_VERBS)
        )

    # Metadata readers use their modules' own helpers. Other manual verbs
    # and the COMMAND_MAP fallback still need the cross-referencing cluster.
    # Explicit one-shot reads need no deferred lifecycle helpers.
    if args_list[0] == "pr-watch":
        relearn_rc = cli_relearn.check_pr_watch_relearn(args_list[1:])
        if relearn_rc is not None:
            return relearn_rc
        from . import pr_cli
        if not (len(args_list) >= 4 and args_list[1] in ("snapshot", "status", "threads", "diff")
                and "/" in args_list[2] and not args_list[2].startswith("-")) and args_list[1:2] not in (["inventory"], ["population"], ["snapshot-batch"]):
            _ensure_cluster_loaded()
        try:
            return pr_cli.cmd_pr_watch_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130
    if (
        args_list[0] not in {
            "state-root", "coordination-readiness", "config-root", "knowledge",
            "refresh-guards", "terminal", "lease",
        }
        and args_list[:2] not in (["repos", "list"], ["repos", "map"])
    ):
        _ensure_cluster_loaded()

    # Services uses manual dispatch for passthrough support --
    # argparse can't handle "unknown subcommand = service name".
    if args_list[0] == "services":
        from . import services_cli

        try:
            return services_cli.cmd_services_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Repos uses manual dispatch for subcommand flexibility.
    if args_list[0] == "repos":
        from . import repos_cli

        try:
            return repos_cli.cmd_repos_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Identifiers (cross-repo identifier-blocklist sweep) -- manual dispatch.
    if args_list[0] == "identifiers":
        from . import identifier_blocklist_cli

        try:
            return identifier_blocklist_cli.cmd_identifiers_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Accounts (gh identity catalog) -- manual dispatch.
    if args_list[0] == "accounts":
        from . import repos_cli

        try:
            return repos_cli.cmd_accounts_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Forks (durable confirmed fork-publish registry) -- manual dispatch,
    # mirroring 'accounts'. Own module (not repos_cli) to stay under the
    # per-module line-count cap.
    if args_list[0] == "forks":
        from . import forks_cli

        try:
            return forks_cli.cmd_forks_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Copilot identity (Copilot CLI's own login, distinct from gh) -- manual
    # dispatch, mirroring 'repos'/'accounts'.
    if args_list[0] == "copilot-identity":
        from . import copilot_identity_cli

        try:
            return copilot_identity_cli.cmd_copilot_identity_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    if args_list[0] == "refresh-guards":
        from . import guarded_anchors

        return guarded_anchors.main(args_list[1:])

    # Related (per-project related repos) -- manual dispatch.
    if args_list[0] == "related":
        from . import related_cli

        try:
            return related_cli.cmd_related_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # state-root (resolve where efforts/visions/logs are written) -- manual
    # dispatch (needs project context; see cmd_state_root_dispatch).
    if args_list[0] == "state-root":
        from . import context_cli

        try:
            return context_cli.cmd_state_root_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # coordination-readiness -- JSON preflight for claim-producing peers.
    if args_list[0] == "coordination-readiness":
        from . import context_cli

        try:
            return context_cli.cmd_coordination_readiness_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # config-root (guarded machine-local setup destination) -- manual dispatch.
    if args_list[0] == "config-root":
        from . import context_cli

        try:
            return context_cli.cmd_config_root_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # knowledge (paired private-repo management) -- manual dispatch.
    if args_list[0] == "knowledge":
        from . import context_cli

        try:
            return context_cli.cmd_knowledge_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # git -- collaboration primitives (manual dispatch).
    if args_list[0] == "git":
        from . import git_cli

        try:
            return git_cli.cmd_git_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # pr-merge -- signal merge consent (apply the consent label). Manual
    # dispatch (owner/name + pr | --all).
    if args_list[0] == "pr-merge":
        from . import pr_cli

        try:
            return cast(Callable[[list[str]], int], getattr(pr_cli, "cmd_pr_merge_dispatch"))(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # pr-research -- read the repo's live provider settings -> policy matrix
    # (#225). Read-only manual dispatch (owner/name).
    if args_list[0] == "pr-research":
        from . import pr_cli

        try:
            return pr_cli.cmd_pr_research_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # pr <verb> namespace -- sugar over the flat pr-* command family.
    if args_list[0] == "pr":
        from . import pr_cli

        try:
            return pr_cli.cmd_pr_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Worktree namespace -- groups the non-launching lifecycle verbs as a
    # discoverable alias over the existing top-level commands.
    if args_list[0] == "worktree":
        from . import services_cli

        try:
            return services_cli.cmd_worktree_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    _manual_verb_modules = {
        "lease": ("lease_cli", "run_lease"),
        "fleet": ("list_views_cli", "run_fleet"),
        "reconcile": ("reconcile_cli", "run_reconcile"),
        "delegates": ("delegate_cli", "run_delegates"),
        "startup-reconcile": ("startup_reconcile_cli", "run_startup_reconcile"),
        "terminal": ("terminal_control_cli", "run_terminal_control"),
    }
    if args_list[0] in _manual_verb_modules:
        mod_name, func_name = _manual_verb_modules[args_list[0]]
        mod = __import__(f"{__package__}.{mod_name}", fromlist=[mod_name])
        try:
            manual_dispatch: Callable[[list[str]], int] = getattr(mod, func_name)
            return manual_dispatch(args_list[1:])
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130

    # Hook guardrails (manual dispatch: hook name + git passthrough args).
    if args_list[0] == "hook":
        from . import hooks as _hooks

        name = args_list[1] if len(args_list) > 1 else ""
        return _hooks.run_hook(name, args_list[2:])

    # (_LAZY_DISPATCH_TABLE fast path is checked earlier, before the
    # blanket _ensure_cluster_loaded() call above.)

    # First arg is a known subcommand → parse normally
    _load_full_command_surface()
    if args_list[0] in COMMAND_MAP:
        parser = build_parser()
        args = parser.parse_args(args_list)
        handler = COMMAND_MAP.get(args.command)
        if not handler:
            parser.print_help()
            return 1
        try:
            return handler(args)
        except KeyboardInterrupt:
            print("\nCancelled.")
            return 130
        except Exception as e:
            if not _is_expected_cli_error(e):
                raise
            output.err(str(e))
            return 1

    # Reject unrecognized bare-word subcommands -- only --flags pass
    # through to the launch flow.  Without this guard, typos and
    # non-existent namespaces (e.g. "worktrees") silently fall into
    # cmd_launch -> resolve, which may spawn an unwanted worktree.
    if not args_list[0].startswith("-"):
        return cli_relearn.render_unknown_subcommand(
            args_list[0], args_list[1:], list(_ALL_KNOWN_VERBS)
        )

    guarded_launch = cli_relearn.guard_agent_interactive_launch(
        force_tty=_force_tty, passthrough_args=args_list
    )
    if guarded_launch is not None:
        return guarded_launch
    _need("cmd_launch")
    return cmd_launch(args_list)


def console_entry() -> None:
    """Compatibility entry retaining the root's late-bound main callable."""
    from .consumer_telemetry import instrument
    from .current_roster_entry import run_legacy_console
    run_legacy_console(instrument(main))


def __getattr__(name: str) -> Any:
    """Load lazy exports on first lookup before falling back to the full legacy surface."""
    if name.startswith("__") and name.endswith("__"):
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    found, value = _main_lazy_exports.resolve(name, globals(), __package__ or "agent_worktrees")
    if found:
        return value
    if not _FULL_SURFACE_LOADED:
        _load_full_command_surface()
        try:
            return globals()[name]
        except KeyError:
            pass
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _main_lazy_exports.LAZY_NAMES)


if __name__ == "__main__":
    console_entry()
