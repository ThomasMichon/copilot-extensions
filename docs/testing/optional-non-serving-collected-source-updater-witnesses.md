# Optional non-serving collected-source updater witnesses

Set `COPILOT_TEST_NATIVE_SOURCE_SIMPLE=1` and select
`plugins/agent-worktrees/tests/test_source_simple_native.py` through the bounded
test runner. SSH, Machines and MCP exercise real materialized native provisioning,
the collected source updater and canonical installed-owner lifecycle admission.
The witnesses check installed module/interpreter/distribution identity, original command
binding, default fixture config/SQLite identity, exact selected-source
currentness, completion-preserving reuse and global help after prepared inputs
become unavailable. Machines and MCP retain their CMD-only Windows global launchers.
MCP also checks its source-qualified operational module version separately from
the installed distribution's package version. Its fixture explicitly sets
`AGENT_MCP_NO_CUTOVER=1` and `AGENT_MCP_NO_VERSION_REAP=1`, checking that the
collected step retains both opt-outs. This qualifies construction/publication,
not live daemon replacement, stale-process cleanup or serving readiness.
The original owner is built with a higher package label than the selected source
to distinguish publisher delivery, actual installed version and exact source
selection without imposing version ordering. The helper code remains current;
this is not a claim that arbitrary older helper ABIs are supported.

Use short Windows and private Linux-native temporary paths. The Windows witness
also compares persistent User PATH fingerprints; contained installers may update
only their child process environment. Source receipts and account homes remain
synthetic fixtures, not Git admission, production data-format/serving proof,
service-role adoption or a full eligible-portfolio rollout. No required unit-only
CI packet is expanded, and none of these witnesses starts a resident service.
Companion controls in `tools/test_native_source_manifest_publication.py` exercise
the actual native publication blocks with a refusing SDK child, retaining prior
manifest bytes and the original-owner argv without a success-shaped result.
