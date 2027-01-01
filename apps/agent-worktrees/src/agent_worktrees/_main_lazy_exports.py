"""Pure-data lazy import table for ``agent_worktrees.__main__``.

Keeps ``import agent_worktrees.__main__`` cheap by resolving heavyweight
subsystems and compatibility re-exports individually on first access via
``__getattr__`` / ``_need()``, without triggering ``_load_full_command_surface()``.
"""

from __future__ import annotations

import importlib
from typing import Any

LAZY_MODULES: dict[str, str] = {
    # Heavy stdlib modules not required at import time
    "_socket": "socket",
    "contextlib": "contextlib",
    "dataclasses": "dataclasses",
    "hashlib": "hashlib",
    "platform": "platform",
    "secrets": "secrets",
    "shutil": "shutil",
    "signal": "signal",
    "subprocess": "subprocess",
    # Package submodules previously imported eagerly at top level
    "_cfg": ".config",
    "_procs_module": ".procs",
    "_svc": ".services",
    "_terminal_launch": ".terminal_launch",
    "_worktree_status_compute_mod": ".worktree_status_compute",
    "activity": ".activity",
    "cfg": ".config",
    "charter_metadata": ".charter_metadata",
    "claim_kinds_registry": ".claim_kinds_registry",
    "claimant_mod": ".claimant",
    "claims_rank": ".claims_rank",
    "codename_tracking": ".codename_tracking",
    "disposition_history": ".disposition_history",
    "effort_focus": ".effort_focus",
    "fin": ".finalize",
    "front_door_cli": ".front_door_cli",
    "git_ops": ".git_ops",
    "handoff_trace": ".handoff_trace",
    "hydration_catalog": ".checkout_hydration_catalog",
    "inst": ".installer",
    "launch_registry": ".launch_registry",
    "list_cache": ".list_cache",
    "locks": ".locks",
    "loop_governance_mod": ".loop_governance",
    "pane_lifecycle": ".pane_lifecycle",
    "permissions": ".permissions",
    "pr_config": ".pr_config",
    "pr_ops": ".pr_ops",
    "procs": ".procs",
    "profile_assignment": ".profile_assignment",
    "prune": ".prune",
    "reciprocal_presentation": ".reciprocal_presentation",
    "reclaim": ".reclaim",
    "session_context_mod": ".session_context",
    "sessions": ".sessions",
    "sessions_pane_retire": ".sessions_pane_retire",
    "startup_policy": ".startup_policy",
    "state_root_mod": ".state_root",
    "terminal_identity": ".terminal_identity",
    "tracking": ".tracking",
    "tracking_lifecycle": ".tracking_lifecycle",
    "worktree_identity": ".worktree_identity",
    "worktree_status_audit": ".worktree_status_audit",
}

LAZY_ATTRS: dict[str, tuple[str, str]] = {
    # agent_procutil
    "detached_kwargs": ("agent_procutil", "detached_kwargs"),
    "no_window_kwargs": ("agent_procutil", "no_window_kwargs"),
    "_windowless_daemon_kwargs_impl": ("agent_procutil", "windowless_daemon_kwargs"),
    "windowless_python_env": ("agent_procutil", "windowless_python_env"),
    # resident_recovery
    "_shared_dispatch_lazy": (".resident_recovery", "dispatch_lazy"),
    # copilot_launch_prefs
    "_normalize_bash_forwarding": (".copilot_launch_prefs", "normalize_bash_forwarding"),
    "resolve_launch_pref_flags": (".copilot_launch_prefs", "resolve_launch_pref_flags"),
    # manager_launch_cli
    "cmd_launch": (".manager_launch_cli", "cmd_launch"),
    # process_launcher
    "_apply_process_launcher": (".process_launcher", "apply_process_launcher"),
    "_bind_execution_directory": (".process_launcher", "bind_execution_directory"),
    "_native_option_tokens": (".process_launcher", "native_option_tokens"),
    "_quote_powershell_command": (".process_launcher", "quote_powershell_command"),
    "apply_process_launcher": (".process_launcher", "apply_process_launcher"),
    "bind_execution_directory": (".process_launcher", "bind_execution_directory"),
    "native_option_tokens": (".process_launcher", "native_option_tokens"),
    "quote_powershell_command": (".process_launcher", "quote_powershell_command"),
    # update_stage
    "cmd_stage_update": (".update_stage", "cmd_stage_update"),
    "_discover_plugin_dir": (".update_stage", "discover_plugin_dir"),
    # front_door_cli re-exports
    "_extract_project_flag": (".front_door_cli", "_extract_project_flag"),
    "_installed_sibling_slugs": (".front_door_cli", "_installed_sibling_slugs"),
    "_CORE_SLUGS": (".front_door_cli", "_CORE_SLUGS"),
    "_PROJECT_ARG_SLUGS": (".front_door_cli", "_PROJECT_ARG_SLUGS"),
    "_PROJECT_CHDIR_VERBS": (".front_door_cli", "_PROJECT_CHDIR_VERBS"),
    "_chdir_verb_for": (".front_door_cli", "_chdir_verb_for"),
    "_resolve_project_checkout": (".front_door_cli", "_resolve_project_checkout"),
    "_caller_project_worktree": (".front_door_cli", "_caller_project_worktree"),
    "_worktrees_verbs": (".front_door_cli", "_worktrees_verbs"),
    "_canonical_slug": (".front_door_cli", "_canonical_slug"),
    "_sibling_binstub": (".front_door_cli", "_sibling_binstub"),
    "_route_to_sibling_plugin": (".front_door_cli", "_route_to_sibling_plugin"),
    "_safe_cwd": (".front_door_cli", "_safe_cwd"),
    "_git_toplevel": (".front_door_cli", "_git_toplevel"),
    "_NO_PROJECT_COMMANDS": (".front_door_cli", "_NO_PROJECT_COMMANDS"),
    "_is_no_project_invocation": (".front_door_cli", "_is_no_project_invocation"),
    "_is_registered_project": (".front_door_cli", "_is_registered_project"),
    "_guard_project_scope": (".front_door_cli", "_guard_project_scope"),
    "_anchor_for_project": (".front_door_cli", "_anchor_for_project"),
    "_reverse_lookup_project": (".front_door_cli", "_reverse_lookup_project"),
    "_cwd_is_inside_project": (".front_door_cli", "_cwd_is_inside_project"),
    "_resolve_active_project": (".front_door_cli", "_resolve_active_project"),
    "cmd_help_unrouted": (".front_door_cli", "cmd_help_unrouted"),
    "_worktree_manager_path": (".front_door_cli", "_worktree_manager_path"),
    "_launch_probe_env": (".front_door_cli", "_launch_probe_env"),
    "_probe_worktree_manager_version": (".front_door_cli", "_probe_worktree_manager_version"),
    "_usable_worktree_manager": (".front_door_cli", "_usable_worktree_manager"),
    "_worktree_manager_health": (".front_door_cli", "_worktree_manager_health"),
    "_CONTROL_PLANE_PROVIDERS_DIR_ENV": (".front_door_cli", "_CONTROL_PLANE_PROVIDERS_DIR_ENV"),
    "_CONTROL_PLANE_PROVIDER_ENV": (".front_door_cli", "_CONTROL_PLANE_PROVIDER_ENV"),
    "_WORKTREE_MANAGER_ENGINE_ARGV_ENV": (".front_door_cli", "_WORKTREE_MANAGER_ENGINE_ARGV_ENV"),
    "_WORKTREE_MANAGER_REPO_URL": (".front_door_cli", "_WORKTREE_MANAGER_REPO_URL"),
    "_WORKTREE_MANAGER_INSTALL_SH": (".front_door_cli", "_WORKTREE_MANAGER_INSTALL_SH"),
    "_WORKTREE_MANAGER_INSTALL_PS1": (".front_door_cli", "_WORKTREE_MANAGER_INSTALL_PS1"),
    "_worktree_manager_root": (".front_door_cli", "_worktree_manager_root"),
    "_current_version_slot": (".front_door_cli", "_current_version_slot"),
    "_usable_worktree_manager_launcher_dir": (".front_door_cli", "_usable_worktree_manager_launcher_dir"),
    "_agent_worktrees_launch_command": (".front_door_cli", "_agent_worktrees_launch_command"),
    "_resolve_direct_launch_plan": (".front_door_cli", "_resolve_direct_launch_plan"),
    "_wait_for_launch_child": (".front_door_cli", "_wait_for_launch_child"),
    "_run_post_exit_for_direct_launch": (".front_door_cli", "_run_post_exit_for_direct_launch"),
    "_run_direct_launch_fallback": (".front_door_cli", "_run_direct_launch_fallback"),
    "_exec_worktree_manager": (".front_door_cli", "_exec_worktree_manager"),
    "_bundled_picker_available": (".front_door_cli", "_bundled_picker_available"),
    "cmd_manager_install_trigger": (".front_door_cli", "cmd_manager_install_trigger"),
    "_is_headless_project": (".front_door_cli", "_is_headless_project"),
    "_is_noninteractive_invocation": (".front_door_cli", "_is_noninteractive_invocation"),
    "cmd_noninteractive_bare": (".front_door_cli", "cmd_noninteractive_bare"),
    "cmd_headless_bare": (".front_door_cli", "cmd_headless_bare"),
    "dispatch_bare_invocation": (".front_door_cli", "dispatch_bare_invocation"),
    # worktree_status_compute / worktree_status_audit
    "_worktree_status_fact": (".worktree_status_compute", "_worktree_status_fact"),
    "_worktree_status_compute": (".worktree_status_compute", "compute"),
    "cmd_worktree_status_audit": (".worktree_status_audit", "cmd_worktree_status_audit"),
    # tracking controller aliases
    "_controller_metadata": (".tracking", "_controller_metadata"),
    "_controller_findings": (".tracking", "_controller_findings"),
    # worktree_creation
    "_carve_paired_knowledge": (".worktree_creation", "_carve_paired_knowledge"),
    "_create_worktree_core": (".worktree_creation", "_create_worktree_core"),
    "_creation_parent_session": (".worktree_creation", "_creation_parent_session"),
    "_journal_owner_reciprocal_claim": (".worktree_creation", "_journal_owner_reciprocal_claim"),
    "_paired_knowledge_allocation_preflight": (".worktree_creation", "_paired_knowledge_allocation_preflight"),
    "_prepare_worktree_source": (".worktree_creation", "_prepare_worktree_source"),
    "_stamp_and_compose_paired_knowledge": (".worktree_creation", "_stamp_and_compose_paired_knowledge"),
    # launch_environment & launch_preflight
    "_build_env": (".launch_environment", "_build_env"),
    "LaunchPreflight": (".launch_preflight", "LaunchPreflight"),
    "LaunchPreflightError": (".launch_preflight", "LaunchPreflightError"),
    # handoff_cutover
    "_STAGE13_CLAIM_RETRIES": (".handoff_cutover", "_STAGE13_CLAIM_RETRIES"),
    "_STAGE13_CLAIM_RETRY_DELAY_S": (".handoff_cutover", "_STAGE13_CLAIM_RETRY_DELAY_S"),
    "_conclude_retired_predecessor": (".handoff_cutover", "_conclude_retired_predecessor"),
    "_dispatch_handoff_repair": (".handoff_cutover", "_dispatch_handoff_repair"),
    "_handoff_cutover_retire_result": (".handoff_cutover", "_handoff_cutover_retire_result"),
    "_handoff_cutover_retry_result": (".handoff_cutover", "_handoff_cutover_retry_result"),
    "_handoff_cutover_spawn_result": (".handoff_cutover", "_handoff_cutover_spawn_result"),
    "_latest_handoff_cutover_retry_handoff": (".handoff_cutover", "_latest_handoff_cutover_retry_handoff"),
    "_maybe_emit_stage_13": (".handoff_cutover", "_maybe_emit_stage_13"),
    "_resolve_handoff_cutover_target": (".handoff_cutover", "_resolve_handoff_cutover_target"),
    "_resolve_retire_pane_mux_session": (".handoff_cutover", "_resolve_retire_pane_mux_session"),
    "_settle_predecessor_session_claim": (".handoff_cutover", "_settle_predecessor_session_claim"),
    "_wait_for_handoff_candidate": (".handoff_cutover", "_wait_for_handoff_candidate"),
    # worktree_identity
    "_adopt_linked_worktree": (".worktree_identity", "_adopt_linked_worktree"),
    "_infer_worktree_id_from_cwd": (".worktree_identity", "_infer_worktree_id_from_cwd"),
    "_infer_worktree_id_from_worktree_root": (".worktree_identity", "_infer_worktree_id_from_worktree_root"),
    "_worktree_id_from_git": (".worktree_identity", "_worktree_id_from_git"),
    "_worktree_path_for_id": (".worktree_identity", "_worktree_path_for_id"),
    "resolve_worktree_id_by_codename": (".worktree_identity", "resolve_worktree_id_by_codename"),
    # status_segment_cache & output
    "_StatusSegmentCache": (".status_segment_cache", "_StatusSegmentCache"),
    "_emit_register_session_result": (".output", "_emit_register_session_result"),
}

LAZY_NAMES: frozenset[str] = frozenset(LAZY_MODULES) | frozenset(LAZY_ATTRS)


def _import_target(target: str, package: str) -> Any:
    if target.startswith("."):
        return importlib.import_module(target, package)
    return importlib.import_module(target)


def resolve(name: str, namespace: dict[str, Any], package: str) -> tuple[bool, Any]:
    """Resolve one lazy export into ``namespace`` without loading the full CLI surface."""
    mod_target = LAZY_MODULES.get(name)
    if mod_target is not None:
        mod = _import_target(mod_target, package)
        namespace[name] = mod
        return True, mod
    attr_target = LAZY_ATTRS.get(name)
    if attr_target is not None:
        target, attr = attr_target
        mod = _import_target(target, package)
        value = getattr(mod, attr)
        namespace[name] = value
        return True, value
    return False, None
