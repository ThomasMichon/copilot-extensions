"""Re-export the original in-process HTTP-52 checkpoint compatibility cases."""

from test_bridge_http52_probe_selection import (
    test_later_capture_uses_new_cases_without_accepting_old_packet_identity
    as test_later_capture_uses_new_cases_without_accepting_old_packet_identity,
    test_malformed_provenance_reaches_shared_validation
    as test_malformed_provenance_reaches_shared_validation,
    test_original_checkpoint_keeps_its_probe_map_when_live_selection_changes
    as test_original_checkpoint_keeps_its_probe_map_when_live_selection_changes,
    test_probe_count_json_types_cannot_impersonate_integer_evidence
    as test_probe_count_json_types_cannot_impersonate_integer_evidence,
    test_export_validation_rejects_coerced_probe_counts
    as test_export_validation_rejects_coerced_probe_counts,
    test_nonobject_packet_is_reported_without_aborting_registry_validation
    as test_nonobject_packet_is_reported_without_aborting_registry_validation,
)
