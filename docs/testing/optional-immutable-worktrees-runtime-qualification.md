# Optional immutable Worktrees runtime qualification

The manual `installation-context-acceptance.yml` selector
`immutable_runtime=true` runs `tests/test_python_runtime_dev_live.py` through
the canonical isolated `agent-worktrees` plugin runner, preceded by the focused
installation-context descriptor-metadata regression. That regression retains an
open file's identity across path replacement without trusting its fdescfs entry.
The legacy lifecycle fixture declares its disposable directory marketplace and
verifies that the original command binding survives removal of the source.
Its four native matrix
cells use two explicit jobs with literal Linux (`ubuntu-latest`) and macOS
(`macos-latest`) runner routes, each with a `legacy`/`namespaced` mode matrix
and fail-fast disabled. Python and `UV_PYTHON` are 3.11,
matching the supported first-adopter floor. No host-state opt-in, live
installation or service deployment is used.

Namespaced installation management requires Bash 4.4+. The macOS namespaced
cell selects Homebrew Bash and records its actual version;
it does not weaken the guard or skip the case. Legacy macOS keeps stock Bash.
The Worktrees installer carries its already-selected Bash into context queries,
staged children and helper publication instead of rediscovering a different
`bash` after a PATH change. Missing supported native tooling fails qualification.
Only that disposable optional macOS namespaced cell installs a missing Homebrew
Bash, without Homebrew auto-update or installation cleanup. Existing Bash is reused;
legacy macOS and all other cells never install it. Canonical test-dependency
seasoning and the Bash version guard remain unchanged. Copied POSIX
fixtures redirect the SDK's current `canonical_path_into` account-home seam;
they leave the source SDK and the runner's actual account profile unchanged.
The copied Python fixture follows the typed passwd accessors; its existing
POSIX/Windows regression checks quoted homes and unchanged original SDK bytes.
The PowerShell transport uses the already-redirected Python SDK resolution.

The three migrated native source fixtures also request complete preparation
again before installation and require its original snapshot and unchanged
completion record. A fail-only guard forbids fresh construction on that repeat.
The profile and service-less programs retain their original shared deadline;
the global-owner fixture uses its existing isolated subprocess environment.
That fixture queries the actual installed owner's native interpreter and uses
it for complete preparation and reuse, then checks the prepared target
environment before installation. The pytest/bootstrap interpreter is not an
implicit deployment target, and the offline constructor's interpreter-match
and no-download guards remain unchanged.
`tools/test_native_application_fixture.py` qualifies that fixture guard and its
failure propagation with substituted providers. Static compilation of the
embedded programs is not native execution or proof of a configured-feed hit.

`tools/test_installer_dependency_policy.py` checks that copied configuration
loads its sibling argument grammar even with a foreign ambient module, and
refuses a missing sibling. The real application handoff and changed-wheel,
installed-content and origin controls in `tools/test_local_install_source.py`
exercise that companion loading through staged nested environments.

The complete-application orchestration controls in that file substitute the
profile process while exercising its real CLI and readback inside a held
toolchain context. They reject parent imports of Packaging/the profile module,
foreign target markers, changed source records, incomplete profiles and foreign
worker maps. Build controls retain pre-publication source checks and check
workspace mutation after the profile continuation. These source/actor controls
do not establish an actual cold-interpreter bootstrap or native feed/backend
qualification.
The isolated provider-entry control additionally runs the actual `-I -B`
CLI help entry from a poisoned working directory and `PYTHONPATH`, requiring
its own sibling tools without preparing an environment or contacting a feed.
The Windows scratch-Git control in `tools/test_promote_release.py` disables
the fixture repository's long-path setting, then checks out and stages a file
beyond 260 characters through the canonical promotion helper. Cleanup and the
unchanged repository configuration are checked too. Use the existing short-path
test-directory owner so Git's separate administrative-directory limit does not
mask the long-file behavior; no host configuration is changed.

The toolchain controls in `tools/test_build_python_artifacts.py` also exercise
reuse-only resolution: a matching retained environment is queried again;
absent, partial, unmarked and foreign-source/interpreter slots cannot create
staging or provision a replacement. The source orchestration controls retain
the same complete-application toolchain beyond compact Windows source cleanup,
including deep output paths, while preserving standalone first-party lifetime.
These are substituted-process/path controls, not native retained-environment
or automatic complete-output reuse qualification.

Complete-output reuse controls exercise the existing source/wheel/profile
validators without constructing an environment. They reject changed complete
bytes and, even with refreshed custody digests, changed wheel/application
semantics; incompatible target, extras, policy or toolchain; and incoming-source
mutation. Provider/CLI actors distinguish cache misses from worker failures,
timeouts, foreign maps and late source changes, forbid cold-parent Packaging
imports, and prevent construction replay. Transport controls accept one
same-root sibling completion but reject foreign or mixed preparation roots.
Stable-base selection is checked independently of the caller's venv path.
These source/actor controls do not establish native retained-toolchain survival,
an actual configured-feed cache hit, installed update behavior or performance.

The cold-selection controls in
`plugins/agent-worktrees/tests/test_python_runtime_install.py` reject installed
process-helper imports while exercising the vendored SDK's current/LKG
selection for direct and nested environments, plus an empty installation.
Their coupled construction controls retain canonical contained-driver context;
running them outside that context is not permission to bypass driver custody.

`worktree-manager/tests/test_bootstrap_source.py` checks the cold Dev adapter's
complete-input context, original repair SDK and driver source-digest ordering.
Input-exit failures cannot repeat installation or dispatch the requested
command. These substituted-actor controls do not qualify a real cold bootstrap.

The `application_adapter` packet in `tools/test_local_install_source.py` qualifies the explicit prepared
downstream composition API. Four refusal controls stop changed selection,
missing application, mismatched construction and Manager-native ownership
before construction. `tools/test_application_adapter_journey.py` retains the
contained synthetic application journey: real UV
construction, setup/start, unchanged repeat, changed-declaration refusal before
callbacks, a failed-start selected generation with unchanged last-known-good, distinct repair
with the new declaration and the published stable command.
The `application-adapter` contract in `tools/run-manager-runtime-acceptance.py`
explicitly selects the ordered source-input, application-preparation, selection, install, repeat, refusal,
failed-start, retry and physical-command items for both plugin and standalone
forms. Each form retains one disposable source/application/runtime across its
phases. Every item has 30 seconds, including its fixture work; one contained
300-second group includes all application preparation, both forms and cleanup.
Source freezing and application-profile construction remain separate bounded
items; both retain the complete original dependency graph and production checks.
The existing managed `agent-worktrees` test environment must already be prepared;
this contract never bootstraps tooling or prepares an application outside that group.
It is a changed per-phase allocation, **not** an original single-30-second pass.
The runner supplies exact node order and requires all 18 unique, successful
JUnit cases before accepting the journey. A later phase without its predecessors
refuses; an independently selected phase reports only partial coverage.
Function-scoped environment restoration and canonical group cleanup retain
custody on failure and timeout. Native child and routing deadlines are unchanged.
The source receipt and application are fixtures,
not authenticated release/deployment evidence. Native Windows qualification
does not qualify Linux, resident-service readiness or an adopter's host rollout;
these cases do not expand required unit-only CI.

```bash
gh workflow run installation-context-acceptance.yml --ref <published-workflow-branch> \
  -f immutable_runtime=true -f immutable_runtime_ref=<full-40-hex-candidate-commit>
```

Publish the candidate normally first; the dispatch branch must contain this
workflow definition. `immutable_runtime_ref` accepts only a full immutable
40-hex commit, or empty to select `github.sha`. Branch names, PR refs and short
SHAs are refused before checkout. Checkout does not persist credentials; each
job verifies and records the actual SHA, parents, interpreter and platform.
The workflow definition's dispatch ref is distinct from the source SHA tested.

Each matrix cell runs:

```bash
tools/run-tests installation-context \
  --test-file tests/test_digest_cache_hardening.py -k darwin_metadata \
  --timeout 120 --plugin-timeout 240
tools/run-tests agent-worktrees \
  --test-file tests/test_python_runtime_dev_live.py -k <legacy-or-namespaced> \
  --timeout 2500 --plugin-timeout 2700
```

The 50-minute job envelope covers the existing 2700-second plugin suite plus
setup. It does not raise the 2400-second test-item cap or the 480-second
production deadline. The plugin runner prepares its own isolated, seasoned
tooling. Selecting this lane suppresses the default diagnostics, while all
other explicit selectors keep their routes. It adds no schedule, required CI
gate or Windows rotation coverage.

Workflow contract tests and CI enablement are not native qualification. Inspect
all four cells' actual selected test outcomes and skips against the recorded
candidate SHA; only real Linux/macOS execution can establish native PASS.
