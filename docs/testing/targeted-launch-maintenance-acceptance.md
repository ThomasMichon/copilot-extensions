# Targeted launch-maintenance acceptance

Manually dispatch `windows-coverage-rotation.yml` with the candidate `ref` and
`launch_maintenance: true` to run Worktrees, Manager and shared-driver launch-maintenance
selections through the existing hardened, network-isolated Linux container
wrapper. The resolved source SHA, exact selector, wrapper invocation and actual
exit status are recorded in each execution artifact. The ordinary daily
nine-plugin portfolio is unchanged. A targeted run never files the shared
portfolio failure issue, even when it targets `dev`.

This exercises native Bash handoff, canonical driver coordination and explicit
failure behavior, not Windows broker activation, installed rollout or every
integration family. The disabled Windows rotation stays disabled; local
contained Windows evidence is recorded separately. Required PR CI and promotion
retain their existing unit-only policy.

The Worktrees selection also includes `test_standalone_provisioning.py`.
It checks zero foreground optional-planner work, both opt-outs, unchanged
default preview and resident scheduling, and return while a real finite
reconciliation child remains blocked. That child is a synthetic downstream
worker, not an installer or serving runtime. The packet does not establish
full cold-start latency, installed adoption or Windows/Linux interchangeability.

The native launcher status packet submits the current canonical `update --auto`
request twice within one launch and requires exactly one child invocation.
Missing, error, legacy-lock, in-progress and completed legacy staging observations
remain byte-for-byte unchanged; they are not update-admission or completion
authority. Windows shells and native Bash exercise their own launcher bodies.
