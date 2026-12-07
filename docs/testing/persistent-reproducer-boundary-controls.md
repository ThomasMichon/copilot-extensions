# Persistent reproducer boundary controls

`tools/test_reproducer_lab_boundary.py` exercises the pure
[`tools/reproducer-lab/`](../../tools/reproducer-lab/README.md) declaration and static
Docker-observation controls. Run that selector through the caller's bounded
test supervisor and selected Python/pytest environment. It invokes no Docker,
service, network, dependency installation or resource lifecycle operation.
Exact integer budget boundaries, forbidden/missing exposures, foreign or
duplicate mounts, minimal environment and physical-identity fields are tested.
Even a clean synthetic observation retains explicit unavailable measurement,
egress, exclusive-custody and guest/runtime qualification requirements; this
is not an admission result or persistence proof.
`tools/test_reproducer_lab_monitoring.py` adds storage-only threshold, reserve,
cadence, lifetime, loss/resume and failed-refresh controls, mocked finite
Docker-reader seams and local synthetic guest-traversal files. Run both selectors
through the same bounded supervisor. The actual reader reuses `agent-procutil`
for bounded caller-owned Docker clients; its guest probe has a separate deadline.
The controls invoke no real Docker or service action and do not qualify
persistence, egress, exclusive custody, native capture or strict pre-effect
support. Ordinary-volume thresholds are monitored, never hard quotas. Those
separately authorized native experiments remain open. No unconditional promotion
or platform matrix is added.

`tools/test_reproducer_lab_network.py` adds bounded synthetic observations of
the exact internal bridge network, explicit subject/peer IDs, complete endpoint
membership, external attachment refusal, physical replacement, retained resume
selection and the final command's deadline. Run all three reproducer selectors
together through the bounded supervisor. Static boundary controls also require
the exact private `/tmp` and `/run` flags and declared byte sizes.
These are mocked network inspections and static tmpfs configuration assertions,
not actual egress, guest mount-table, peer-runtime or custody qualification.

`tools/test_reproducer_lab_source.py` adds in-process immutable-source metadata
and mocked materializer controls. The separately selected
`tools/reproducer-lab/source_native_tests.py` uses actual local Git against a
fresh synthetic repository to prove one-commit source closure, dirty/untracked
exclusion and no copied source config/hooks or older history, using actual
SHA-1 and SHA-256 materialization. Pure command controls require system/user
attribute-policy exclusion separately from Git configuration exclusion.
Run either through the bounded supervisor; the native filename is outside
default discovery and does not join required PR/promotion CI.
Neither lane builds an image, creates Docker resources, installs dependencies
or qualifies an executing guest's source or service runtime.

`tools/test_reproducer_lab_mounts.py` covers the opt-in effective volatile-mount
reader using synthetic tables, mocked Docker and local directory-descriptor
fixtures. It checks bounded table bytes/records, read-only root, exact private
tmpfs capacity/flags/owner/mode, distinct devices, nested/shadowed mount refusal,
retained physical selections and failed/expired observations. Run it with the
other pure selectors through the bounded supervisor. It queries no real guest
or host mount table and does not qualify the complete guest mount policy,
executing source/runtime, egress, custody or persistence. No native lane or
unconditional CI matrix is added.

`tools/test_reproducer_lab_offline.py` covers the operator-selected single-container
offline path: compatible v1 internal defaults, explicit `network_mode: "none"`,
kernel byte/record limits, up/loopback flags, route/address checks and before/after
configuration drift. Fake sockets require the actual no-route error for both
families and reject success, refusal, permission errors, timeout or unsupported
families without fallback. Mocked Docker pins resources around the finite probe.
Run it with the other pure selectors through the bounded supervisor. No real
socket, host kernel inventory, bridge, resource creation or service is exercised;
actual offline qualification and remaining custody/runtime gates remain open.
