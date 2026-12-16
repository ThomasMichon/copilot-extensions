"""Re-export the original in-process HTTP-52 checkpoint compatibility cases."""

from test_bridge_http52_probe_selection import (
    test_later_capture_uses_new_cases_without_accepting_old_packet_identity
    as test_later_capture_uses_new_cases_without_accepting_old_packet_identity,
    test_malformed_provenance_reaches_shared_validation
    as test_malformed_provenance_reaches_shared_validation,
    test_on_disk_packet_matches_the_probe_map_for_its_checkpoint
    as test_on_disk_packet_matches_the_probe_map_for_its_checkpoint,
    test_original_checkpoint_keeps_its_probe_map_when_live_selection_changes
    as test_original_checkpoint_keeps_its_probe_map_when_live_selection_changes,
)
