# Optional native source-profile updater witness

Set `COPILOT_TEST_NATIVE_SOURCE_PROFILE=1` and select
`plugins/agent-worktrees/tests/test_source_profile_native.py` through the bounded
test runner. The two native-shell cases exercise base and provider-exec source
construction through the actual collected updater and canonical lifecycle
helper, selected-profile currentness, installed code/global CLI help, retained
config and SQLite file identity, and unchanged completion reuse in disposable
homes. Native source calls do not pass a profile override. The fixture reuses
the existing copied-account adapter on POSIX; production OS-profile resolution
is unchanged. Its synthetic source receipt is not merged-source provenance.

The base case uses a shared 360-second work deadline, 380-second child and
400-second item limit; provider-exec retains 230/250/270 seconds respectively.
Both remain inside the existing bounded runner, with unchanged assertions and
cleanup. These qualification envelopes are not install-performance targets.
Short fixture names avoid Windows native-extension DLL path
limits; no production root or system setting changes. This is opt-in, not a
new required CI matrix, fleet/role enablement, full portfolio rollout, production
data-format compatibility or performance qualification. Companion unit controls
are Containers' `test_runtime_source_target.py`, Worktrees'
`test_update_runtime_target.py` and Manager's `test_runtime_source_update.py`.

> The canonical testing guide is the root [`TESTING.md`](../../TESTING.md) index,
> which [`AGENTS.md`](../../AGENTS.md) links and summarizes; the per-plugin
> release/versioning rules live in [`docs/pipelines.md`](../pipelines.md).
