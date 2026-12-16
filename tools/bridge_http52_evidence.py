"""HTTP-52 owner membership; all earlier generations remain immutable evidence."""

from functools import partial
from dataclasses import replace
from pathlib import Path
from typing import Any

import bridge_http51_evidence as retained
import bridge_http_retained_evidence as common
import bridge_http47_evidence as previous
import bridge_http48_installation
from launch_wrapper_assets_ref import load_manifest_groups

installation = bridge_http48_installation
GENERATION = 52
VECTOR_SCHEMA = "http52-owner-membership-cases-v1"
INPUT = common.CONTRACT + "inputs/http52/owner-membership.json"
PRIMARY = previous.CURRENT + "http52-owner-membership.json"
FAMILY = "http52-owner-membership-asgi-v1"
CAPTURE = "tools/capture_bridge_http52.py"
REGISTRY = common.REGISTRY
SCOPE = (
    retained.SCOPE + "; membership transcripts use a virtual reader clock; "
    "separate deadline-expiry and actual SQLite VM-cutoff probes; "
    "not wall-clock read qualification; portable launch joins actual archive/policy readers, "
    "ASGI/SQLite and driver HTTP with controlled SDK, native mux, provider process, SSH, "
    "Owner, claims, forwards and POSIX-to-private-scratch namespace fixtures; "
    "discovery consumes controlled source stdout with live reporter rename, withdrawal "
    "and malformed-envelope retention controls; "
    "native SDK receiving joins real Node/API/SQLite with controlled SDK events, "
    "without installation or process admission; "
    "original selector-omitting ordinary SDK consumers use the unconfigured provider "
    "without replacing configured governance or portable admission; "
    "not native Copilot, mux, remote authentication or installed qualification"
)
POLICY = common.POLICY


def _current_source(path: str) -> str:
    if (
        path.startswith("plugins/agent-bridge/extensions/agent-bridge/")
        and not path.endswith("/extension.mjs")
    ):
        return "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/" + path.rsplit("/", 1)[1]
    return path


_RETAINED_AFFECTED = (
    *retained.AFFECTED,
    *(previous.PREFIX + name for name in (
        "acp_client.py", "acp_callbacks.py", "acp_current_requests.py",
        "session_current_requests.py", "resume_cli_contract.py",
        "event_tool_statistics.py", "session_tool_statistics.py",
        "owner_membership_schema.py",
        "cli_mode_models.py", "cli_mode_provider.py", "db_inbox_custody.py",
        "live_inbox_models.py", "plugin_readiness.py", "routes/live_startup_controls.py",
        "receiving_cli.py", "receiving_bundle.py", "receiving_mux.py",
        "session_lifecycle_cli.py", "worktree_writer_observation.py",
        "retained_writer_transport.py",
        "native_send_history.py", "native_send_settlement.py", "native_send_settlement_schema.py",
        "native_send_settlement_cli.py", "startup_observation.py",
        "acquisition_worktree_writer.py", "acquisition_writer_inspection.py", "acquisition_authority.py",
        "acquisition_cli.py", "acquisition_contract.py", "acquisition_custody_schema.py",
        "acquisition_journal.py", "acquisition_runtime.py", "acquisition_store.py",
        "routes/acquisitions.py", "session_handoff.py", "session_resume.py",
        "session_start.py", "session_core.py", "session_drain_gate.py", "session_prompts.py",
        "worktree_head.py", "worktree_lineage.py",
        "workspace_creation.py", "creation_custody.py", "session_start_models.py",
        "workspace_creation_cli.py", "service_start_cli.py",
        "client.py", "routes/sessions.py", "client_session_start.py", "client_protocol_floor.py",
        "models.py", "resume_handoff_cli.py",
        "client_answers.py", "live_questions.py", "live_question_validation.py",
        "live_representation.py", "represented_pending.py", "result_snapshot.py",
        "routes/live_questions.py",
        "mux_question_forms.py", "mux_question_backend.py", "mux_questions.py",
        "mux_question_cli.py", "routes/mux_questions.py",
        "mux_question_schema.py", "serving_runtime.py",
        "live_delivery_state.py", "live_delivery_client.py", "live_message_cli.py",
        "routes/live_delivery_state.py",
        "creation_worktree_writer.py", "creation_writer_schema.py",
        "creation_writer_inspection.py",
        "retained_session_recovery.py", "routes/session_resume.py",
        "retained_metadata_contract.py", "retained_metadata_import.py",
        "retained_metadata_lineage.py", "retained_metadata_recovery.py",
        "client_retained_metadata.py", "routes/retained_metadata.py", "client_worktrees.py",
        "retained_worktree_resume.py", "worktree_metadata.py", "target_inventory.py",
        "target_resolution_cli.py", "session_start_cli.py",
        "workspace_transport_identity.py",
        "session_maintenance_cli.py", "session_targeting_cli.py",
        "session_host_launch_custody.py", "session_host/local_spawner.py",
        "cold_outages.py", "session_host/launcher.py", "session_host_connection.py",
        "session_manager.py", "startup_progress.py",
        "db_sessions.py", "db_maintenance.py",
        "session_lifecycle.py",
        "_peer_launch.py",
        "status_schema.py", "status_store.py", "status_producers.py",
        "status_notices.py", "status_runtime.py", "status_remote.py",
        "status_carrier.py", "routes/status.py", "client_status.py",
        "events.py", "live_message_receipts.py", "remote_operations.py",
        "restored_app.py", "app.py", "runtime_transfer.py", "routes/execution_context.py",
        "dispatch_origin.py", "dispatch_cli_origin.py", "persisted_session_views.py", "acquisition_plugins.py",
        "acquisition_local_launch.py", "creation_local_launch.py",
        "worktree_native_resume.py", "singleton_resume.py", "agent_registry_resolver.py", "routes/dispatch_tasks.py",
        "routes/worktrees.py", "routes/worktree_reporting.py",
        "compatible_inbox.py", "runtime_custody.py", "inbox_consumer_schema.py",
        "message_contracts.py", "db_operations.py",
        "live_backfill.py",
        "loop_governance.py", "session_inspection.py",
    )),
    *("plugins/agent-worktrees/src/agent_worktrees/" + name for name in (
        "retained_record_writer.py", "resource_relationship_cli.py", "tracking_write.py",
        "session_binding_cli.py", "session_tracking_cli.py",
        "tracking_session_registration_write.py", "tracking_session_lifecycle_write.py",
    )),
    "plugins/agent-bridge/extensions/agent-bridge/metadata.mjs",
    "plugins/agent-bridge/extensions/agent-bridge/machine-context.mjs",
    "plugins/agent-bridge/extensions/agent-bridge/retained-delivery.mjs",
    "plugins/agent-bridge/extensions/agent-bridge/remote-driver.mjs",
    "plugins/agent-bridge/extensions/agent-bridge/questions.mjs",
    "plugins/agent-bridge/extensions/agent-bridge/delivery-state.mjs",
    "plugins/agent-remote-driver/extensions/agent-remote-driver/control-client.mjs",
    "plugins/agent-remote-driver/extensions/agent-remote-driver/startup-client.mjs",
    "libs/venue-copilot/src/venue_copilot/portable_mux.py",
    "libs/machine-transport/src/machine_transport/local_execution.py",
)
AFFECTED = tuple(_current_source(path) for path in _RETAINED_AFFECTED) + (
    "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/__init__.py",
    "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/extension.mjs",
    "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/announce.mjs",
    "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/bridge-endpoint.mjs",
    "libs/copilot-driver-core/src/agent_remote_driver/bridge_extension/plugin-readiness.mjs",
    "libs/copilot-driver-core/src/agent_remote_driver/session_host/bundle.py",
    "libs/agent-procutil/src/agent_procutil/_daemon_instance_io.py",
)
EXTRA_PATHS = (
    *retained.EXTRA_PATHS, INPUT, CAPTURE, "tools/bridge_http52_evidence.py",
    "tools/bridge_capture_progress.py",
    "plugins/agent-bridge/contract/inputs/http52/native-send-settlement.json",
    "plugins/agent-bridge/tests/test_http52_capture_probes.py",
    "plugins/agent-bridge/tests/test_http52_owner_capture.py",
    "plugins/agent-bridge/tests/test_native_send_unavailable.py",
    "plugins/agent-bridge/tests/test_native_send_settlement.py",
    "plugins/agent-bridge/tests/test_native_send_settlement_process.py",
    "plugins/agent-bridge/tests/test_native_send_settlement_frontend.py",
    "plugins/agent-bridge/docs/native-send-settlement.md",
    "plugins/agent-bridge/tests/test_host_status.py",
    "plugins/agent-bridge/tests/test_host_status_remote.py",
    "plugins/agent-bridge/tests/test_host_status_clients.py",
    "plugins/agent-bridge/docs/host-status-feed.md",
    "plugins/agent-bridge/tests/test_session_inspection.py",
    "plugins/agent-bridge/tests/test_acp_current_requests.py",
    "plugins/agent-bridge/tests/test_inbox_consumer_enrollment.py",
    "plugins/agent-bridge/tests/test_live_inbox_producer.py",
    "plugins/agent-bridge/tests/test_plugin_readiness.py",
    "plugins/agent-bridge/tests/test_receiving_bundle.py",
    "plugins/agent-bridge/tests/test_plugin_readiness_extension.py",
    "libs/copilot-driver-core/pyproject.toml",
    "plugins/agent-bridge/tests/test_portable_mux_joined.py",
    "plugins/agent-bridge/tests/test_worktree_writer_observation.py",
    "plugins/agent-bridge/tests/test_acquisition_runtime.py",
    "plugins/agent-bridge/tests/test_acquisition_writer_inspection.py",
    "plugins/agent-bridge/tests/test_worktree_lineage_authority.py",
    "plugins/agent-bridge/tests/test_worktree_source_evidence.py",
    "plugins/agent-bridge/tests/test_creation_worktree_writer.py",
    "plugins/agent-bridge/tests/test_retained_writer_transport.py",
    "plugins/agent-bridge/tests/test_retained_host_recovery.py",
    "plugins/agent-bridge/tests/test_retained_metadata_recovery.py",
    "plugins/agent-bridge/tests/test_target_resolution_cli.py",
    "plugins/agent-bridge/tests/test_target_inventory.py",
    "plugins/agent-bridge/tests/test_session_selection.py",
    "plugins/agent-bridge/tests/test_worktree_metadata.py",
    "plugins/agent-bridge/tests/test_gc.py",
    "plugins/agent-bridge/tests/test_creation_writer_resume.py",
    "plugins/agent-bridge/tests/test_full_session_status_cli.py",
    "plugins/agent-bridge/tests/test_live_questions.py",
    "plugins/agent-bridge/tests/test_live_delivery_state.py",
    "plugins/agent-bridge/tests/delivery-state.test.mjs",
    "plugins/agent-bridge/tests/test_mux_questions.py",
    "plugins/agent-bridge/tests/test_mux_question_client.py",
    "plugins/agent-bridge/tests/test_db_adoption.py",
    "plugins/agent-bridge/tests/test_runtime_serving.py",
    "plugins/agent-bridge/tests/test_runtime_restore.py",
    "plugins/agent-bridge/tests/test_runtime_controls.py",
    "plugins/agent-bridge/tests/test_runtime_transfer.py",
    "plugins/agent-bridge/tests/test_roster_runtime.py",
    "plugins/agent-bridge/docs/mux-question-answers.md",
    "plugins/agent-bridge/tests/questions.test.mjs",
    "plugins/agent-bridge/tests/retained-extension.test.mjs",
    "plugins/agent-bridge/tests/test_execution_context.py",
    "plugins/agent-bridge/tests/metadata.test.mjs",
    "plugins/agent-bridge/tests/bridge-endpoint.test.mjs",
    "libs/machine-transport/tests/test_local_execution.py",
    "plugins/agent-bridge/docs/live-question-answers.md",
    "plugins/agent-bridge/tests/test_workspace_creation.py",
    "plugins/agent-bridge/tests/test_dispatch_session_origin.py",
    "plugins/agent-bridge/tests/test_dispatch_cli_origin.py",
    "plugins/agent-bridge/tests/test_dispatch_origin_cli.py",
    "plugins/agent-bridge/tests/test_worktree_native_resume.py",
    "plugins/agent-bridge/docs/dispatch-session-origin.md",
    "plugins/agent-bridge/docs/retained-acquisition-writer.md",
    "plugins/agent-worktrees/tests/fixtures/worktree_record_owner.py",
    "plugins/agent-bridge/tests/fixtures/portable-mux-sdk.mjs",
    "plugins/agent-bridge/tests/fixtures/worktree_list_source.py",
    "plugins/agent-bridge/tests/test_live_inbox_runtime.py",
    "plugins/agent-bridge/tests/test_versioned_inbox_consumers.py",
    "plugins/agent-bridge/tests/test_unconfigured_sdk_receiving.py",
    "plugins/agent-bridge/tests/test_inbox_custody.py",
    "plugins/agent-bridge/tests/test_retained_sdk_recovery.py",
    "plugins/agent-bridge/tests/fixtures/retained-sdk-consumer.mjs",
    "plugins/agent-bridge/tests/legacy_inbox_schema.py",
    "plugins/agent-bridge/tests/test_http47_launch_audit.py",
    "plugins/agent-bridge/launch-wrapper-assets.json",
    "plugins/agent-bridge/packaged-assets.json",
    *(path.relative_to(Path(__file__).resolve().parents[1]).as_posix()
      for plugin in ("agent-codespaces", "agent-worktrees")
      for path in sorted(
          (Path(__file__).resolve().parents[1] / "plugins" / plugin / "src").rglob("*.py"),
      ) if "__pycache__" not in path.parts),
    *(declaration.source_relative(name)
      for manifest in ("packaged-assets.json", "launch-wrapper-assets.json")
      for declaration in load_manifest_groups(
          Path(__file__).resolve().parents[1] / "plugins/agent-bridge", manifest_name=manifest,
      )
      for name in declaration.files),
)
EXTRA_PATHS = tuple(_current_source(path) for path in EXTRA_PATHS)
_RETAINED_PROBES = {
    **retained.PROBES,
    "test_versioned_enrollment_migrates_24_legacy_replays_without_effects": 4,
    "test_versioned_rejection_is_terminal_and_sender_correlated": 12,
    "test_versioned_control_start_is_one_shot_and_unknown_cannot_be_rejected": 4,
    "test_versioned_old_database_first_touch_and_original_key_survive_rejection": 2,
    "test_versioned_control_begin_race_and_authentication_preserve_one_effect_grant": 2,
    "test_additive_schema_first_touch_serializes_concurrent_openers": 1,
    "test_required_message_semantics_refuse_an_older_provider_before_post": 1,
    "test_receiver_rejection_never_projects_requested_urgency_as_delivery": 1,
    "test_prior_receiver_cannot_silently_ignore_new_required_message_semantics": 4,
    "test_real_node_consumer_settles_original_versioned_rows_through_asgi": 4,
    "test_native_receiver_must_still_own_the_registered_worktree": 2,
    "test_versioned_sender_observes_original_receiver_rejection_without_resending": 2,
    "test_required_message_semantics_cannot_fall_through_to_legacy_delivery": 2,
    "test_terminal_control_audit_keeps_original_context_and_legacy_retention": 2,
    "test_history_replay_api_acknowledges_acceptance_not_event_count": 6,
    "test_history_replay_empty_batch_has_only_one_atomic_acceptance": 1,
    "test_http_and_both_cli_aliases_use_copied_core_without_cursor_or_input_effects": 1,
    "test_inspect_json_names_older_daemon_inspection_gap_without_retry": 1,
    "test_semantic_projection_is_bounded_content_free_and_not_ping_progress": 1,
    "test_real_cli_settles_original_through_advertised_provider_without_sending": 2,
    "test_executing_cli_declares_settlement_without_contacting_a_daemon": 1,
    "test_ordinary_sender_preserves_proved_settled_key_refusal": 1,
    "test_explicit_reobservation_recovers_lost_settlement_without_another_turn": 1,
    "test_mixed_settlement_modes_refuse_before_input_or_client": 7,
    "test_unsupported_running_provider_refuses_before_mutation": 4,
    "test_unavailable_existing_client_refuses_without_ensure_or_settlement": 1,
    "test_post_commit_unknown_response_never_retries_or_replays_prompt": 6,
    "test_drain_winning_the_turn_lock_refuses_settlement": 1,
    "test_missing_authentication_cannot_reach_settlement_owner": 1,
    "test_reporter_naming_overrides_stored_names_without_retargeting_agent": 3,
    "test_invalid_reporting_context_does_not_replace_last_good_inventory": 11,
    "test_real_source_stdout_refresh_renames_and_withdraws_without_row_changes": 1,
    "test_actual_sdk_facade_loads_the_core_without_suite_services": 5,
    "test_core_extension_helper_contracts": 1,
    "test_readiness_and_existing_delivery_node_contracts": 1,
    "test_real_cli_reports_unavailable_before_constructing_native_admission": 2,
    "test_other_commands_keep_existing_unavailable_client_behavior": 1,
    "test_transport_distinguishes_preflight_from_a_lost_post_response": 3,
    "test_origin_cli_reaches_actual_keyed_owner_without_acquisition": 2,
    "test_origin_creation_client_composes_required_selected_peer_capabilities": 6,
    "test_origin_creation_client_rechecks_after_cutover_without_baseline_replay": 1,
    "test_origin_creation_client_invalid_scope_refuses_before_peer_discovery": 6,
    "test_origin_cli_invalid_forms_refuse_before_connect": 10,
    "test_origin_client_negotiates_mode_capability_before_acquisition": 10,
    "test_connected_cli_creation_persists_before_delivery_and_replays": 1,
    "test_unconfirmed_first_save_keeps_pending_effect_without_prompt_or_relaunch": 1,
    "test_original_snapshot_survives_restart_heartbeat_alias_and_mutable_targeting": 1,
    "test_resume_into_existing_conversation_preserves_its_stamp_or_absence": 2,
    "test_resume_gate_never_stamps_provisional_or_legacy_identity": 1,
    "test_incoherent_origin_refuses_registration_without_claiming_reservation": 3,
    "test_foreign_driver_cannot_claim_origin_and_failed_fold_rolls_back_first_save": 1,
    "test_legacy_and_opaque_storage_remain_unattributed": 1,
    "test_schema45_upgrade_preserves_legacy_absence_and_requires_writable_preparation": 1,
    "test_current_schema_without_origin_storage_is_not_silently_repaired": 2,
    "test_origin_rejects_malformed_or_cross_assignment_evidence": 9,
    "test_origin_detaches_nested_input_and_legacy_request_digest_is_unchanged": 1,
    "test_acquisition_refuses_unqualified_modes_and_other_assignments": 3,
    "test_acquisition_first_save_replay_restart_and_reassignment_keep_birth": 1,
    "test_legacy_acquisition_reuse_never_backfills_origin": 1,
    "test_keyed_http_creation_retains_origin_and_rejects_changed_or_dropped_stamp": 1,
    "test_public_origin_requires_keyed_prepared_workspace": 5,
    "test_unsupported_target_refuses_before_worktree_effects": 1,
    "test_acquisition_venue_refusal_is_terminal_before_launch_gating": 3,
    "test_worktree_resume_responses_keep_known_origin": 4,
    "test_real_resolver_refuses_elevation_before_relay_start": 10,
    "test_rename_is_visible_on_next_request_without_restarting_or_rewriting_records": 1,
    "test_standalone_uses_shared_unmapped_host_semantics": 3,
    "test_unavailable_or_ambiguous_config_never_uses_the_daemons_cached_roster": 1,
    "test_current_context_route_retains_bridge_authentication": 1,
    "test_execution_context_extension_controls": 1,
    "test_explicit_hostname_conflict_is_not_resolved_by_the_machine_key": 2,
    "test_legacy_profiles_without_ssh_aliases_keep_native_guest_naming": 2,
    "test_machine_rename_rollover_retains_alias_and_cli_claim": 1,
    "test_accepted_behind_question_is_explicit_not_failed_and_keyed_retry_is_one_row": 1,
    "test_consumption_releases_wait_without_turn_end_or_reply": 1,
    "test_missing_partial_stale_or_reincarnated_observer_is_unknown": 1,
    "test_receipt_loss_after_admission_cannot_be_reported_as_refused": 2,
    "test_invalid_wait_refuses_before_admission": 3,
    "test_combined_reply_or_startup_wait_is_refused_before_admission": 2,
    "test_current_client_refuses_unsupported_provider_before_send": 1,
    "test_invalid_cli_timeout_is_parser_error_before_client_creation": 3,
    "test_observation_rejects_duplicate_categories": 1,
    "test_real_cli_parser_send_and_existing_receipt_share_one_http_ledger": 1,
    "test_module_cli_observes_over_loopback_without_starting_service": 1,
    "test_extension_pending_snapshot_and_capability_wire": 1,
    "test_host_status_coalesced_flow": 1,
    "test_host_status_shared_host_stream": 1,
    "test_host_status_prior_and_rollback_refusal": 1,
    "test_host_status_legacy_timeout_compatibility": 1,
    "test_live_question_provider_advertises_actual_capability": 1,
    "test_passive_native_correlation_is_exact_and_charged_to_its_budget": 4,
    "test_current_native_roundtrip_and_durable_outcome": 2,
    "test_authentication_mismatch_and_single_use_refusals": 1,
    "test_terminal_completion_restart_and_process_replacement_revoke_observation": 1,
    "test_question_answers_do_not_follow_session_aliases": 1,
    "test_native_rejection_and_uncertainty_are_not_acceptance": 2,
    "test_unclaimed_timeout_withdraws_and_missing_required_field_refuses": 1,
    "test_old_provider_refuses_before_mutation_and_new_provider_gets_pinned_shape": 1,
    "test_cli_live_branch_preserves_owned_answer_and_permission_boundaries": 1,
    "test_http_choice_and_freeform_are_verified_audited_and_single_use": 2,
    "test_terminal_first_and_changed_inputs_never_send_keys": 5,
    "test_restart_expiry_and_other_session_tokens_have_no_input_authority": 1,
    "test_key_failure_is_unknown_and_blocks_reinspection_after_restart": 3,
    "test_mux_storage_requires_writable_preparation_before_passive_adoption": 3,
    "test_foreground_serves_real_authenticated_routes_only_after_fenced_commit": 1,
    "test_pane_replacement_after_navigation_stops_before_enter": 1,
    "test_preissued_inspection_cannot_bypass_an_uncertain_sibling_attempt": 1,
    "test_same_screen_has_one_admission_even_with_two_inspection_tokens": 1,
    "test_authentication_and_malformed_permission_mixed_answers_have_no_effect": 1,
    "test_native_answering_and_multifield_or_permission_evidence_prevent_fallback": 1,
    "test_ambiguous_rendering_never_parses_as_an_answerable_form": 7,
    "test_completion_requires_a_new_exact_answer_echo_not_old_history": 1,
    "test_completion_accepts_only_right_aligned_native_duration_annotations": 1,
    "test_only_known_native_decorations_are_volatile": 1,
    "test_http_clock_ticks_preserve_the_same_one_use_inspected_screen": 1,
    "test_backend_uses_selected_owner_and_exact_confirmed_native_pane": 1,
    "test_old_provider_never_receives_mux_mutation_and_writes_are_not_retried": 1,
    "test_cli_mux_does_not_start_a_daemon_or_touch_native_or_permission_paths": 1,
    "test_required_creation_writer_cli_carries_requirement_to_actual_client": 4,
    "test_required_creation_writer_cli_invalid_input_refuses_before_connect": 10,
    "test_required_creation_writer_cli_rejects_remote_before_connect": 2,
    "test_writer_status_requires_full_exact_session_before_discovery": 3,
    "test_writer_status_uses_negotiated_original_observation": 4,
    "test_private_deadline_exhaustion_is_a_typed_gap_without_wallclock_sleep": 1,
    "test_private_deadline_uses_precise_elapsed_time_not_coarse_ticks": 3,
    "test_unknown_owner_large_history_has_actual_private_vm_cutoff": 1,
    "test_selected_owner_capture_does_not_scan_unrelated_registries": 1,
    "test_only_writable_bootstrap_prepares_lookup_indexes": 1,
    "test_actual_local_callback_future_reaches_http_without_history_inference": 1,
    "test_optional_wire_is_explicit_and_never_added_to_old_or_history_reads": 1,
    "test_optional_cli_negotiates_actual_provider_before_sending_new_query": 4,
    "test_actual_cli_optional_parser_declaration_and_http_frame_join": 1,
    "test_live_waiters_change_without_changing_event_positions": 2,
    "test_waiter_capture_before_wait_race_does_not_wait_for_backstop": 1,
    "test_live_qualification_replacement_terminal_and_reader_cleanup": 1,
    "test_replaced_same_log_handle_keeps_exact_subscriber_and_producer_custody": 1,
    "test_closing_one_current_follower_preserves_other_follower_push": 1,
    "test_optional_block_reserves_space_before_event_tail_and_preserves_page_ends": 1,
    "test_contribution_projection_retains_only_bounded_reported_names": 1,
    "test_statistics_cover_owner_range_not_page_or_repeated_delivery": 1,
    "test_statistics_empty_zero_and_ancillary_failure_keep_source_records": 1,
    "test_statistics_atomic_cut_and_captured_gap_do_not_claim_full_history": 1,
    "test_statistics_large_range_uses_only_bounded_event_projection": 1,
    "test_statistics_only_qualification_change_pushes_on_existing_follower": 1,
    "test_statistics_parser_rejects_malformed_or_cross_cut_claims": 20,
    "test_statistics_wire_is_optional_and_independent_of_current_requests": 1,
    "test_statistics_cli_checks_live_support_without_losing_supported_waiters": 4,
    "test_statistics_actual_cli_parser_http_join_and_strict_legacy": 1,
    "test_portable_scope_never_leaks_a_seed_to_the_legacy_inbox_before_enrollment": 1,
    "test_portable_reload_keeps_its_native_binding_and_uses_the_existing_cas": 1,
    "test_remote_enrollment_requires_the_original_portable_reservation": 7,
    "test_retained_startup_admission_requires_its_original_ready_input": 24,
    "test_legacy_request_serialization_does_not_send_a_new_selector": 1,
    "test_original_sdk_wire_works_with_genuinely_unconfigured_governance": 2,
    "test_original_sdk_compatibility_does_not_replace_configured_or_portable_admission": 8,
    "test_original_sdk_process_recovery_preserves_original_receipts": 2,
    "test_original_sdk_receiving_rechecks_the_registered_venue_before_effects": 8,
    "test_explicit_native_receiving_keeps_its_registered_venue_support": 2,
    "test_native_sdk_receiving_needs_no_installation_or_process_custody": 2,
    "test_native_reload_keeps_offered_original_consumer_and_never_resends_begun_work": 2,
    "test_native_inbox_preserves_real_target_and_ingress_boundaries": 10,
    "test_native_mode_is_explicit_and_unknown_selectors_cannot_downgrade": 2,
    "test_native_inbox_survives_closed_installation_epoch_without_relaxing_controls": 2,
    "test_native_poll_does_not_promote_unverified_legacy_startup_input": 2,
    "test_native_receiving_does_not_replay_or_block_on_older_unconfirmed_work": 6,
    "test_native_receiving_does_not_reacquire_custody_after_metadata_refresh": 6,
    "test_native_sdk_process_recovery_uses_original_receipts_without_installation_context": 2,
    "test_v46_migration_retains_original_begun_handoff_and_requires_writable_preparation": 1,
    "test_readonly_poll_never_claims_or_expires_mutation_controls": 1,
    "test_bridge_provider_receiver_and_extensions_share_one_conversation": 2,
    "test_carrier_failures_settle_owned_tree_and_streams": 2,
    "test_provider_owner_uses_the_actual_client_interface": 1,
    "test_health_observes_canonical_writer_selection_without_launch": 5,
    "test_repeated_health_reuses_real_resolver_but_refreshes_selected_slot": 2,
    "test_repeated_health_retains_packaged_validator_but_rechecks_cell_receipts": 1,
    "test_unknown_or_changed_slot_never_certifies_a_build": 10,
    "test_same_cell_health_rechecks_peer_selection_without_launch": 11,
    "test_required_writer_round_trips_through_the_existing_http_owner": 1,
    "test_required_writer_survives_stopped_resume_and_later_acquisition": 2,
    "test_required_handoff_retry_reuses_original_successor_after_lineage_failure": 4,
    "test_required_handoff_retains_unknown_effect_without_replacement": 2,
    "test_required_writer_refuses_provider_type_change_before_persist_or_launch": 5,
    "test_required_writer_resume_exhaustion_cannot_recreate": 1,
    "test_required_handoff_retries_registration_on_original_native": 3,
    "test_required_registration_failure_detaches_before_normal_send": 2,
    "test_required_queued_send_refusal_keeps_startup_recovery_dormant": 1,
    "test_required_writer_refuses_before_native_effects": 7,
    "test_retained_acquisition_and_later_lineage_use_actual_owner_processes": 1,
    "test_retained_session_receiver_refuses_changed_scope_without_resident_fallback": 12,
    "test_retained_writer_inspection_cli_http": 3,
    "test_retained_writer_inspection_unavailable_http": 4,
    "test_creation_writer_preparation_preserves_unpinned_rows_and_readonly_refuses": 1,
    "test_keyed_creation_writer_retains_original_scope_and_strict_resume": 1,
    "test_required_creation_resume_refuses_changed_custody_before_effect": 4,
    "test_required_resume_real_parser_client_rechecks_provider": 4,
    "test_required_resume_invalid_form_refuses_before_discovery": 5,
    "test_required_resume_worktree_selector_refuses_before_discovery": 1,
    "test_required_resume_cannot_fallback_or_accept_replacement": 3,
    "test_required_resume_pins_capability_peer_during_observer_cutover": 1,
    "test_keyed_creation_writer_rehydrates_same_native_without_reselection": 1,
    "test_keyed_creation_writer_concurrent_replay_and_changed_key_do_not_reallocate": 1,
    "test_keyed_creation_writer_reconciles_lost_completion_without_new_native": 1,
    "test_keyed_creation_writer_refuses_changed_custody_before_effects": 5,
    "test_keyed_creation_writer_cannot_retrofit_or_replace_original_journal": 1,
    "test_required_creation_writer_parser_rejects_unsupported_forms": 6,
    "test_required_creation_writer_client_refuses_unsupported_active_provider": 4,
    "test_required_creation_writer_rechecks_capability_after_provider_cutover": 1,
    "test_required_creation_writer_round_trips_through_actual_http_owner": 1,
    "test_creation_writer_inspection_refuses_changed_owner_without_effects": 4,
    "test_required_creation_writer_inspection_rejects_ignored_legacy_query": 1,
    "test_keyed_creation_handoff_retains_original_successor_and_seed": 2,
    "test_keyed_creation_registration_failure_retains_native_and_dormancy": 1,
    "test_keyed_creation_uses_actual_retained_serializer_and_preserves_claim": 1,
    "test_retained_recovery_resumes_same_native_once_without_prompt_drain": 1,
    "test_ordinary_resume_preserves_completed_recovery_permission_hold": 1,
    "test_uncertain_retained_recovery_never_relaunches_or_falls_back": 1,
    "test_retained_recovery_round_trips_through_actual_http_native_owner": 1,
    "test_native_stop_race_retains_hold_and_records_no_native_entry": 1,
    "test_retained_recovery_denies_unconfirmed_native_owners_before_invocation": 9,
    "test_retained_recovery_cli_negotiates_and_never_replays_native_request": 5,
    "test_terminal_creation_writer_remains_inspectable_without_reopening": 1,
    "test_real_host_boundary_retains_stop_and_uncertain_custody": 11,
    "test_retained_recovery_cannot_enter_while_exact_session_end_is_active": 1,
    "test_retained_recovery_gc_preserves_original_inspection_handles": 14,
    "test_successor_recovery_journal_retains_original_handle": 2,
    "test_retention_query_work_scales_with_history": 4,
    "test_malformed_terminal_recovery_retains_original_and_successor": 8,
    "test_existing_v44_database_prepares_retained_recovery_without_rewriting_guards": 1,
    "test_missing_metadata_adopts_distinct_control_epoch_once": 1,
    "test_actual_http_negotiation_and_lost_response_keep_old_send_and_cursor_namespaces_closed": 1,
    "test_prior_passive_receiver_refuses_adopted_schema_before_writable_cutover": 1,
    "test_generic_worktree_resume_cannot_claim_a_gate_before_metadata_recovery": 2,
    "test_adopted_record_keeps_epoch_through_later_stop_resume_and_provider_refresh": 2,
    "test_completed_metadata_recovery_admits_its_journaled_handoff_successor": 1,
}
PROBES = {
    name: count for name, count in _RETAINED_PROBES.items()
    if name != "test_unclaimed_timeout_withdraws_and_missing_required_field_refuses"
}
PROBES.update({
    "test_wait_timeout_keeps_answer_queued_and_missing_required_field_refuses": 1,
    "test_accepted_answer_survives_registration_cleanup_and_database_reopen": 4,
    "test_inspection_expires_only_overdue_unclaimed_answers": 3,
})
TEST = "plugins/agent-bridge/tests/test_http52_capture_probes.py"
CAPABILITY_VERSIONS = {
    "native_send_settlement": 1,
    "dispatch_acp_session_origin": 1,
    "dispatch_cli_session_origin": 1,
    "host_status_feed": 1,
    **retained.CAPABILITY_VERSIONS, "owner_membership": 52,
    "bridge-session-current-requests-v1": 1,
    "bridge-session-tool-statistics-v1": 1,
    "portable_mux": 1, "portable_inbox": 1, "readonly_plugin_controls": 1,
    "worktree_record_delegation": 1,
    "retained_acquisition_worktree_writer": 1,
    "retained_acquisition_writer_inspection": 1,
    "retained_workspace_creation_writer": 1,
    "retained_workspace_creation_writer_inspection": 1,
    "retained_workspace_creation_writer_resume": 1,
    "retained_native_session_recovery": 1,
    "retained_native_metadata_adoption": 1,
    "retained_worktree_resume": 1,
    "target_inventory": 1,
    "worktree_metadata_hydration": 1,
    "live_question_answers": 1,
    "live_delivery_observation": 1,
    "mux_question_answers": 1,
    "compatible_native_inbox": 1,
    "versioned_messages": 1,
}
SPEC = common.EvidenceSpec(
    GENERATION, INPUT, PRIMARY, FAMILY, AFFECTED, EXTRA_PATHS, PROBES,
    (*retained.SPEC.capability_floors, ("OWNER_MEMBERSHIP_PROTOCOL_VERSION", 52)),
    scope=SCOPE,
    closure_prefixes=(
        "plugins/agent-codespaces/src/", "plugins/agent-worktrees/src/",
    ),
)
_RETAINED_CHECKPOINT = "e1857617f2581808e95450c10d8e1d97f99494e4"
_RETAINED_SPEC = replace(SPEC, probes=_RETAINED_PROBES)
encode = common.encode
digest = common.digest
safe = common.safe
contract = common.contract
baseline = partial(common.baseline, SPEC)
source_snapshot = partial(common.source_snapshot, SPEC)
source_fixture_path = partial(common.source_fixture_path, SPEC)
history = partial(common.history, SPEC)
build_outputs = partial(common.build_outputs, SPEC)
validate_outputs = partial(common.validate_outputs, SPEC)
def validate(
    root: Path, registry: dict[str, Any], loaded: dict[str, Any], errors: list[str], *,
    require_tree: bool = False,
) -> None:
    primary = loaded.get(PRIMARY)
    packet = primary[1] if isinstance(primary, (tuple, list)) and len(primary) > 1 else None
    captured = packet.get("captured_from") if isinstance(packet, dict) else None
    checkpoint = captured.get("commit") if isinstance(captured, dict) else None
    spec = _RETAINED_SPEC if checkpoint == _RETAINED_CHECKPOINT else SPEC
    if isinstance(packet, dict) and "checked_probes" in packet:
        probes = packet["checked_probes"]
        if not isinstance(probes, dict) or any(
            type(name) is not str or type(count) is not int
            for name, count in probes.items()
        ):
            errors.append(f"{spec.label} invalid checked-probe JSON types")
            return
    common.validate(spec, root, registry, loaded, errors, require_tree=require_tree)


validate_http52 = validate
