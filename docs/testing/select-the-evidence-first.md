# Select the evidence first

Agent SSH's `tests/test_health_observation_native.py` has an explicitly selected
positive-authentication packet. Set `AGENT_SSH_HEALTH_NATIVE=1`, then use
`tools/run-plugin-tests.py agent-ssh --test-file tests/test_health_observation.py
--test-file tests/test_health_observation_native.py --allow-explicit-tiers
--test-timeout 110`. On an approved non-root POSIX account, also set
`AGENT_SSH_NATIVE_DISPOSABLE=1` and add `--allow-host-state`. The existing native
client, server and key generator are prerequisites, not installed by the test.
The fixture creates only disposable keys/configuration and a finite loopback
listener. It proves authenticated `exit 0`, missing-host-key and denied-key
refusals, unchanged inputs, and exact caller-owned descendant/listener cleanup.
A fresh isolated Python process executes a copied provider wheel and reads its
packaged capability declaration; the editable test environment alone is not
counted as installed-package proof. Windows also supplies synthetic inherited
POSIX descriptor state. The packet does not qualify a live installation
selection, retained scheduled action, production route, carrier or rollout.

The native Windows tool-hook packet is Worktrees'
`tests/test_native_tool_hook_transport.py`, selected through the canonical runner
with `--allow-explicit-tiers`. Both PowerShell engines enter the actual registered
commands with cold native membership and executable lookup trapped. Synthetic
resident discovery exercises warm refusal/accounting, missing/old/closed peers,
invalid responses and bounded timeouts. Sentinel compatibility helpers must
remain unexecuted; no existing session, installed runtime or SDK probe is a fixture.
The packet records per-entry wall time, not an accepted composed-hook latency
distribution. Actor-free policy/batch/switch and handler admission controls live
in `tools/promotion_unit_tests/test_native_tool_policy.py` and `test_hook_demand.py`.
The original opt-in pre-entry packet retains guard/stop/JSON/cell-prerequisite
controls without selecting a per-tool Python worker. Setup-only cell stamping
still uses its original owner outside the measured hook.
Caller/resident identity-mismatch controls require supersede observations to
remain unavailable without any `gh` launch; the original process-free guard
control also covers a close attempt. The existing native workflow separately
selects the retained batch/live-grant, unmanaged-repository and two-cycle
protection controls. Their disposable residents use original admission and
guards, setup stamps membership outside entry, and native entries must not
start Python or perform executable discovery. Missing-resident behavior remains
in the separate cold transport controls.
The existing native lane explicitly selects the complete command-entry transport
matrix too, rather than only the process-free original-guard control.
Detailed [native tool-hook diagnostics](../../plugins/agent-worktrees/docs/native-tool-hook-diagnostics.md)
cover launch evidence, phase-free controls, buffered/retained clocks and their
limits. These optional observations do not qualify historical causes, observer
overhead, lifetime or composed latency.
Registered post-tool work-count controls require one original membership
validation per event on both engines in legacy and selected-cell contexts.
Direct prepared-read helper calls retain their own admission check.
The same native selection checks caller/resident session mismatch, explicit
session preservation and absent caller identity through real managed admission.
Native transport controls compare the forwarded pre-tool elevation Boolean with
the invoking process's actual token, without requesting elevation. Actor-free
controls retain original cross-repository posture filtering with opposite caller
and resident token states, and stop further guard work at a simulated deadline.
Caller-directory controls also cover absent, explicit, aliased and null fields.
The unit packet also exercises a 128-call batch with repeated missing/raising
guards and a final denial, requiring one recovery message per boundary and a
response inside 64 KiB without dropping the decision or reason.
Large valid warnings and oversized non-BMP or HTML-sensitive reasons require
explicit truncation without losing a confirmed decision. Both native engines
consume the bounded large response through their original 500 ms transport,
including Windows PowerShell 5's HTML-sensitive client reserialization.

The source-only Job-owner and full-portfolio profiles retain the original
native selectors and deadlines. Their sampling, privacy, retention and cleanup
contracts are in
[Owned runner and full-portfolio observation](../../plugins/agent-worktrees/docs/native-tool-hook-diagnostics.md#owned-runner-and-full-portfolio-observation).
Instrumented results remain nonacceptance, including nonreproductions.

The focused Worktrees credential-isolation regression is
`tests/test_git_credential_isolation.py`, selected through the canonical
runner with `--test-file` and `--allow-explicit-tiers`. It runs actual nested
pytest consumers through `isolated_environment` and `run_contained`, with
private home/config/project roots, a synthetic inner-repository credential
pin and a byte-preserved external sentinel configuration. The negative
non-repository unit always substitutes the Git probe: a caller placing
basetemp beneath a checkout must never redirect its credential writes there.
Do not use inline fixture adapters or a live checkout/config as test state.

Prepared-membership tail diagnostics use the opt-in Worktrees
`tests/test_prepared_membership_tail.py` selection. Its typed adapter invokes
the unchanged registered `patch-input` fixture on both real PowerShell engines
and adds fixed wall/CPU boundaries to fixture copies only. Strict framing and
native timeout controls preserve genuine stderr and the original ten-second
child deadline. Use the contained runner with `--allow-explicit-tiers
--test-timeout 30 --timeout 300 --plugin-timeout 300`.
These observations do not explain an earlier timeout, waive a failed run or
replace the complete prepared-membership acceptance portfolio.

Registered-write fixtures also record fixed, content-free RPC phases with
wall-clock and process-CPU observations in their disposable script copies.
The phases distinguish endpoint validation, function entry, caller elevation,
request encoding, connection, send, receive and result encoding. Unknown or
malformed stderr remains an error. Phase-free comparison controls retain the
original scripts without these probes. Probe overhead is included in diagnostic
timings; passing observations are nonreproduction, not an explanation or fix
for an earlier timeout. Production scripts, retries and deadlines are unchanged.

Focused sender, receiver and original-child observations are documented in
[Focused original sender observation](../../plugins/agent-worktrees/docs/native-tool-hook-diagnostics.md#focused-original-sender-observation).

The membership-tail file's `-k registered_policy_timeout_observation` selection invokes
the unchanged `cross-modes` cell composition on both engines. Only that test
module's subprocess namespace is adapted. If its original ten-second entry
times out, the adapter reports fixed shell-build/policy-start/policy-complete
marker counts and partial-output byte counts, never command or output text.
It re-raises the same exception even if observation fails. Pure controls cover
redaction and error preservation; a passing diagnostic is nonreproduction,
not a cause or accepted timeout disposition.

The T2 `test_deployed_anchor_registry_and_bytecode_are_removed_by_native_profile`
case in Worktrees `tests/test_guard_deploy_contract.py` uses the existing
`--allow-explicit-tiers` runner selection. It deploys the actual helper into
a temporary runtime, compiles adjacent bytecode and exercises the finite
uninstall planner and native selective remover, retaining unrelated files.
It never uninstalls an existing runtime or changes the runner's cache policy.

The opt-in native receiving relocation case
`tests/native/test_checkout_relocation_staging.py::test_live_cross_volume_receiving_uses_existing_native_owners`
uses the canonical Worktrees runner with `--allow-explicit-tiers`. Explicit
`RELOCATION_LIVE_ENROLLMENT` names a private JSON input containing newly owned
`primary` and `second` directories on different volumes, the existing
`native_data_dir`, and an approved `native_ports` integer list. Optional
`evidence` names the caller's retained proof file. These are fixture inputs,
not service/runtime-root overrides; ordinary runner isolation remains enabled.
The caller must separately authorize existing-server observations (which can
refresh activity), private fixture creation and exact cleanup. The case never
starts or stops a mux server, limits checkout data to 1 MiB, preserves pure-plan
refusal and uses real live admission rather than a stopped-owner test double.
It records the actual Driver registration observations made during admission
and requires nonempty native coverage for this existing-server qualification;
an empty inventory is not evidence that the authenticated query path ran.
Missing enrollment skips; a skip is not qualification. Retain external fixture
roots and recovery evidence on failure instead of broadening cleanup. The
enrolled anchor, creation database and relocation journal live in a fresh
persistent directory under `second`, outside runner temporary storage. That
state is removed only after every synthetic linked checkout and fixture root
has been cleaned successfully; a failing case retains the original recovery
state with its external copies.

The contained runner suppresses only pytest's optional `*current` temporary
directory convenience links on Windows. RedirectionGuard may permit creating
such a link but refuse pytest's later cleanup traversal. Native symlink APIs,
symlink-specific tests, fixture cleanup and containment remain unchanged.

The explicit owned-scratch source pilot is documented in
[Owned test-runner scratch](../../plugins/agent-worktrees/docs/artifact-scratch.md).
Its `--owned-scratch-owner` option requires an already-available compatible
Worktrees Python owner; ordinary runs and reusable caches keep their existing
behavior. The real consumer qualification is the opt-in Worktrees
`tests/test_artifact_runner.py` T3 packet, not an installed rollout.

The same allocation/process owners support selected disposable commands through
`tools/run-owned-producer.py`; see
[other disposable producers](../../plugins/agent-worktrees/docs/artifact-scratch.md#other-disposable-producers).
The explicit T3 `tests/test_owned_producer.py` packet exercises real analysis,
build, archive, report and qualification-image consumers. Pair it with
`tests/test_artifact_runner_contract.py` and the existing pilot packet after
changing the shared context. Ordinary tests and reusable-cache defaults do not
change; external durable output remains separately owned.

The testing guide is a reference catalog, not a sequential checklist. Read the
lane needed for the changed behavior; the optional packets on its topic pages do
not all become prerequisites for one contribution.

For explicit retirement of a source-bound test environment, see
[Retained test environments and source lifetime](../retained-test-environments.md).
Select `--retirement-ready` on plugin or standalone preparation and execution
to use the separate retirement-aware cache. Existing defaults and legacy caches
do not migrate; older preparers cannot select this namespace through their
existing path helper.
An idle prepared environment can still depend on its checkout. Retirement uses
the runner's existing lease, keeps its directory identity and blocks later
preparation; it does not authorize checkout deletion or retire sibling caches.

| Question | Start here |
|----------|------------|
| What does required PR/promotion testing cover? | [Unit packet](unit-only-promotion-packet.md), [portfolio invariants](test-portfolio-invariants.md), and the bounded [native Windows Resume promotion job](../pipelines.md#composed-candidate-promotion-receipt) |
| How do I run a focused local selection? | [Turn-key runner](the-turn-key-runner.md); select the affected files/contracts rather than the whole portfolio |
| Can I obtain Windows evidence without running tests on my machine? | [Owner-only hosted Windows escape hatch](owner-only-hosted-windows-escape-hatch.md); focused, explicit and independent of required CI |
| What should I do after a run times out? | [Per-test diagnosis and residual runs](per-test-diagnosis-and-residual-runs.md); inspect retained progress before repeating or enlarging a run |
| How do I isolate portable integration? | [Devcontainer isolation](optional-devcontainer-based-isolation-linux.md) and the declared periodic inventory in `tools/periodic-integration-inventory.json` |
| What proves a native or external consumer? | Its explicitly selected optional packet from the [focused packet catalog](focused-packet-catalog.md) or a native topic page in the [testing index](../../TESTING.md), with the actual platform, launch mode and prerequisites; a portable or synthetic pass is not equivalent |
| What are the source checks? | [Lint and contract gates](lint--contract-gates-before-a-push.md), scoped by the contribution policy |

Before a substantial run, name the unmet criterion, selected source/tests and
the result that would change the next action. After a timeout, identify whether
preparation, collection, test execution, a native child, cleanup or the outer
observer hit its limit. A shell read returning "still running" is not a failed
test and does not call for a duplicate launch.

If comparable attempts stop at the same boundary, profile or isolate that
boundary before repeating the broad packet. Preflight fixture inputs, platform
eligibility and faithful consumer selection before expensive qualification.
Reuse supported prepared environments only where doing so preserves the
cold-start, concurrency or lifetime property being tested.

The `installation-context-acceptance.yml` manual `runtime_profiles` selection
includes normal SSH Source/profile preparation on disposable Linux and
Windows runners, alongside its existing profile-reader controls. Preparation
preserves the 180-second prebuild and six-minute job limits, real builders,
dependency feed and cleanup, but does not run the installed
Manager/engine/Fleet lifecycle. Its result qualifies preparation only, not
installed setup or full SSH acceptance. The existing `pr_artifacts` selection
remains the complete lane; selecting it together with `runtime_profiles`
still runs the full lane and omits the redundant preparation-only jobs.

The existing `immutable_runtime_ref` input can independently select a full
lowercase40-hex application Source for these normal SSH jobs. Empty selection
still uses the dispatch commit. The disposable checkout probes that exact
commit and fetches it from its existing `origin` only when absent, with
bounded native children; malformed or unavailable inputs refuse instead of
falling back. The fixture's optional `--source-commit` feeds the existing
Source composer and real profile builders, not a copied constructor patch.
The fixture/workflow source, selected application Source and prepared
dependency inputs are distinct evidence. Testing a published unmerged
candidate supplies feedback on that candidate only, not acceptance of its
whole PR, current-Dev qualification, release or installation authority.
The25-input limit, original selectors, complete dependency bytes, provenance/
health checks, preparation/lifecycle clocks and cleanup remain unchanged.

Keep functional correctness, performance budgets and environment suitability
separate. A supported diagnostic profile or narrower selection can supply
useful evidence without passing the original full acceptance gate. Preserve
that remaining gate, real assertions, cleanup and resource bounds. Required
CI and review remain unchanged; a shared native quiet window still needs its
affected owners' agreement.

## Selected read-only readiness execution

Worktrees' Manager admission packet selects `tests/test_manager_recovery.py`
and `tests/test_manager_application_identity.py`. It covers legacy and canonical
application layouts, actual wheel/package/version and source associations,
configured source precedence and unchanged admission evidence. The separately
selected `tests/native/test_manager_application_reader.py` with
`--allow-explicit-tiers` reads a fresh synthetic application through the real
controller-selection reader in an isolated, no-bytecode Python child. It never
installs, repairs or starts Manager or a service. That first-touch reader proof
is not a successful ordinary suite update or a live installation qualification.

Machines' `tests/test_installation_repair.py -k readonly_environment` runs the
actual platform-native Index gate from a Git checkout with marker-writing local
Git commands and relative PATH entries. It also checks an all-relative PATH
refuses rather than restoring cwd lookup. The existing project-context controls
retain selected-project semantics and unchanged installer cwd.
The same selection includes an actual Bash startup-file control: a relative
`BASH_ENV` must not execute from the read-only child's project cwd, while the
ordinary-action environment retains it. This runs with Git Bash on Windows
or native Bash where available; it is not native POSIX runtime qualification.

Vault's explicit T3 selection is
`tests/test_identity_payload_gate.py -k installed_readiness_does_not_import`
with `--allow-explicit-tiers`. It creates a private namespaced payload/runtime,
places a shadow module in the checkout, and invokes the real payload front door.
The installed module must report missing private service readiness, not import
the shadow. No service is provisioned. Windows covers the CMD/Windows PowerShell
entry and PowerShell 7; POSIX covers its native gate, with unavailable platform
cases skipped rather than credited.

The `payload-invocation` selection
`--test-file tests/test_evaluator_bootstrap_consumers.py --test-file tests/test_readiness_dispatcher_imports.py
-k 'readonly_runtime_excludes_checkout or readiness_dispatcher_preserves_project' --allow-explicit-tiers`
invokes the real dispatchers against private installed modules and
marker-writing checkout shadows. It covers Windows PowerShell, modern
PowerShell and forced Legacy argument passing for CodeSpaces/Containers,
plus Machines/Worktrees on each available native platform. Assertions retain
the selected cwd, installed site packages, isolation, UTF-8 output, no bytecode
and immutable payload files. Worktrees includes project flags, family aliases
and combined compatibility prefixes for both probe commands, qualifying or
refusing the selected provider before import while preserving the original argv.
Run its Windows PowerShell and PowerShell 7 selections as separate bounded
groups on slower hosts; a combined wall-limit failure is not a pass.
Bridge, Codespaces, Containers, Dispatch and MCP also exercise their accepted
global-option prefixes, including value options, abbreviations and applicable
clustered short flags. The `pwsh-legacy` selection forces Legacy native argument
passing. PowerShell script calls use quoted argument literals so the host's
`-File` colon parsing cannot rewrite fixture argv before dispatch. Split large
selections by shell and owner without increasing the existing packet budgets.
Index's
`tests/test_runtime_gate.py -k posix_readiness_parser_never`
separately exercises its inline JSON parser from a checkout containing
`json.py`; a Windows skip is not POSIX evidence.
`libs/configuration-layers/tests/test_configuration_context.py` additionally
launches the actual nested owner prefix against a private installed package
from a shadow-bearing selected project. It checks startup-hook imports,
isolation, UTF-8, site packages, cwd and bytecode immutability through the
canonical sandbox/environment/process-containment APIs.

## Selected native ADO discussion resolution

The focused Worktrees packet `--test-file tests/test_ado_thread_resolution.py
--test-file tests/test_ado_pr_remediation.py --test-file tests/test_pr_readiness.py`
exercises the actual parser, claimant/target admission, native identity and effective
permission evaluator against synthetic ADO responses. It retains a real
frontend/owner process seam and concurrent consumed-ledger owners. The dedicated
frontend packet is `--test-file tests/test_native_thread_resolution.py --test-file
tests/test_native_reviewer_request.py --test-file tests/test_native_cli.py`.
Use the existing contained plugin runner; these are source controls, not live
provider or host-runtime operations.

The controls cover selected status-only PATCH, independent PR state, full
candidate/thread movement, incomplete evidence, refusal, response loss, late
completion, crash/restart, conflicting keys and read-only recovery. New/old
runtime negotiation preserves unsupported results and never calls bulk or raw
forge fallback. Required unit-only CI is unchanged. Native Windows,
installed/account/HTTP and complete three-provider lifecycle acceptance remain
separate; a synthetic pass and platform skips do not qualify them.

Selected reopening adds `--test-file tests/test_ado_thread_reopening.py` to
that Worktrees packet and `--test-file tests/test_native_thread_reopening.py`
to the frontend packet. The shared resolution fixture retains both actual
frontend/owner process compositions and concurrent ledger owners. Reopening
controls cover every supported resolved state, delivered policy, old receiver
refusal through a real process, strict numeric/boolean status evidence,
original unknown/confirmed outcomes after later active/reclosed observations
and unchanged legacy status rejection. These remain opt-in source controls,
not an expansion of required unit-only CI or live-provider qualification.
