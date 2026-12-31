# Unit-only promotion packet

The point-domain receipt units use in-memory receipt bytes to check exact
scope/protocol selection, malformed and duplicate binding refusal, unchanged
protocol-1 metadata, save-time downgrade refusal, late marking and nested/lazy default-reader
drift. They start no actor or native database and create no domain directory.
They also check versioned model/table/dimension ownership and save-time refusal
of dropped, replaced or improperly initialized model bindings. The separately
selected `plugins/agent-index/tests/test_point_model_binding.py` covers native bootstrap/reopen,
same-dimension swaps, cross-facade aliases and missing-binding refusal.
`plugins/agent-index/tests/test_point_source_domain.py` separately covers cold
directory bootstrap/reopen, both cross-domain refusals, default store and
cluster constructors, cached-handle separation and unchanged bytes on refusal.
Late-marked native content, vector, combined-store and sibling-cluster handles
refuse before reads or writes, including empty input and empty inventory.
The same native controls cover relative opens followed by a working-directory
change; in-memory controls cover both duplicate-protocol orders for default
and explicitly selected readers.
The cluster connection regression also marks a destination reached only after
`chdir`: the original handle must keep reading and mutating its original
database without changing the marked destination's files.
The FTS maintenance case uses a real contained child build after a relative
content-store open and `chdir`, proves the original content becomes searchable,
and preserves every marked-destination file without creating a lock there.
Neither lane enables component-shaped reads, applied-version qualification or
v2 execution; selected point-domain handles still refuse legacy operations.

The component-manifest units exercise strict provider-version/semantics records,
exact mutation coverage, monotonic/deletion ordering, equal-version conflicts
and pre-application refusal without importing stores, opening SQLite or starting
an actor. The plugin's
`tests/test_component_manifest.py` separately covers native SQLite reopen/CAS,
legacy-envelope compatibility, preserved polling state and refusal at actual
recovery/prepared/application entrypoints. It also checks transactional refusal
of v8-to-legacy or changed-v8 replacement and premature completion, accepts an
identical retry without losing a retained deletion, reopens the retained
parent and proves ordinary recovery still refuses without callbacks or
checkpoint changes. Downgrade preflight permits an independent SQLite writer
while decoding the expected parent, then binds that parent through exact CAS.
Neither lane qualifies ordered store application, durable
applied-version/deletion evidence, backup recovery or component read isolation.

`plugins/agent-index/tests/test_file_projection.py` is a separately selected
native-store packet for raw point observations. It covers prepared-index
preflight before queries, same-path candidate and retained-ID budgets, duplicate
rows, exact metadata, configured models, provenance, finite vectors, known vector
remnants and backend failure propagation. A 10,001-row synthetic native base
checks indexed file/content/vector plans select only the one requested point.
It is not part of required actor-free unit admission and does not qualify an
ordered receiver, durable tombstones, backup recovery or native Windows execution.

`plugins/agent-index/tests/test_point_reconciliation.py` separately exercises
selected stale-ID cleanup against real cold canonical/two-model stores and a
nonempty component ledger. It checks indexed bounded raw points, poisoned
caller caches, known vector-only remnants, preserved neighboring paths/families,
byte-stable empty/kept calls, all-model preflight and caught native failure
uncertainty. The same native fixture exercises selected aggregate final-path
capacity: exact writer/scope/connection/ledger qualification, poisoned caches,
bounded indexed path plans, preserved other-family occupancy, replacement and
deletion counts, current/projected overflow and prepared zero-tail index budgets.
Empty/deletion/no-op preflight remains byte-stable at the segment ceiling.
Four selected `test_projected_same_path_capacity` controls in
`plugins/agent-index/tests/test_component_application.py` preserve default
legacy multi-family behavior. The actor-free control in
`tools/promotion_unit_tests/test_point_capacity_contract.py` substitutes native
owners while checking canonical qualification, unchanged-family occupancy and
pre-query writer/family refusal.
The required actor-free control in
`tools/promotion_unit_tests/test_point_reconciliation_contract.py` substitutes
native owners while executing cleanup composition, including a saturated later
model and vector-before-canonical effects. Neither packet qualifies provider
ordering, complete point application, a live directory or native Windows.

`plugins/agent-index/tests/test_point_embedding.py` separately composes selected
pair writes against the real cold two-model store and nonempty component ledger.
It covers routed/unclaimed pairs, fresh facades and poisoned caches, reopen
reuse, changed-profile backfill, prepared-vector counts, current canonical
input and exact writer/scope/family/model/index refusal before inference.
Native coverage publication checks prepared actual vectors before SQLite
receipts; wrong/missing vectors and stale input refuse. Caught post-write
preparation failure latches the outer writer dirty instead of publishing
coverage. `test_embedding_pair_reuse.py` retains the default pair/batch controls.
Caught stale input in a later batch and failed selection of a later model also
latch earlier effects; the entire invocation shares the nested writer boundary.
The actor-free controls in
`tools/promotion_unit_tests/test_point_embedding_contract.py` substitute native
and SQLite boundaries while executing scope forwarding, no-op selection,
write/preparation/receipt order and actual-vector-before-receipt composition.
They do not qualify provider ordering, whole-claim/checkpoint completion,
ordinary point application, a live directory or native Windows.

For individual native performance samples, run the existing routing/reopen case:
`PYTEST_ADDOPTS=-s tools/run-tests agent-index --test-file tests/test_point_embedding.py -k selected_pairs_route --allow-explicit-tiers`.
It prints receipt-cold first-write and covered fresh-facade reopen wall/process
CPU time, table opens, fragment/index-segment counts and work counters for two
models, three chunks and batch size two. Timed work includes the open observer
and pair composition, not fixture setup or outer writer entry/exit. OS cache is
uncontrolled and inference is a fixture; two samples are insufficient for tail,
large-corpus, real-model, writer-contention or native Windows qualification.

`plugins/agent-index/tests/test_point_component_application.py` composes the
complete explicit typed-claim application against real native content/model/
ledger owners, retained acquisition and prepared vectors. It covers replacement
cleanup, tombstones, covered reopen, concurrent application refusal, unchanged
parent/polling state and pinned/trailing queue separation. Sealed ordering,
checkpoint and final-clean interruptions reopen without engines or native data
replay; changed claim/acquisition/native/coverage/checkpoint owners refuse.
Real native segment fixtures cover full-ledger and near-capacity multi-point
canonical/vector refusals, per-stream-batch demand, clean retry after no-effect
refusal, and dirty retention after unexpected preflight or publication effects.
Run it separately from `test_component_application.py` and
`test_point_prepared_application.py` so each native packet retains a bounded
execution window. Use `PYTEST_ADDOPTS='-vv --durations=10'` for named progress
and phase timings; a killed quiet run's dots do not identify reusable results.
The existing positive `-k complete_point_application` case with `-s` prints
separate preparation/publication wall/process-CPU samples and work counts for
unapplied and covered reopen. Fixture inference and uncontrolled OS caches are
not production latency, contention, large-corpus or native Windows proof.
The actor-free exact-scope/physical-seal case in
`tools/promotion_unit_tests/test_point_source_domain_contract.py` substitutes
receipt/physical boundaries but executes the source writer. Whole-claim
retirement through ordinary workers, v2 execution, ordinary application and
rollout remain unqualified.

The separate explicit `tests/test_point_completion.py` packet qualifies the
current whole queue pin, every retained target and native/checkpoint outcome,
then exercises queue success before exact pending retirement. It covers covered
reopen without engines, trailing claims, cancellation, stale/partial refusal,
lost-return retries across separate WAL commits, mixed checkpoint/native restores
and abrupt-exit rollback of transactional schema/data transitions. Run this
bounded native packet separately from application/preparation packets. Its
actor-free `tools/promotion_unit_tests/test_point_completion_contract.py` controls
check complete typed-target coverage and qualification/commit/retirement order
in required unit CI; they substitute SQLite/native boundaries, not qualification
of real restores or native Windows. See
[explicit completion](../../plugins/agent-index/docs/component-ledger.md#explicit-whole-claim-completion)
for retry and budget limits.

The explicit `tests/test_point_worker.py` packet composes fully retained targets
through the source writer, preparation, native application, whole-claim completion
and named-component reads. It covers interrupted embedding/cache reuse,
cancellation before publication, incomplete/foreign input refusal, retained
uncertain effects without automatic repair, source-writer contention, trailing
claims, requalifying completed retries and legacy-worker exclusion. Run it as a
separate bounded packet with `--test-file tests/test_point_worker.py
--allow-explicit-tiers`. Two additional actor-free controls in
`test_point_completion_contract.py` qualify publication-before-completion and
failure propagation with native/SQLite/lock effects substituted. Neither packet
enables ordinary v2 execution or qualifies native Windows or live provider
eligibility. See the [retained worker](../../plugins/agent-index/docs/component-ledger.md#explicit-retained-point-worker)
for the caller and budget boundaries.

The explicit `tests/test_azure_devops_point_worker.py` packet composes synthetic
HTTP responses through the actual named-version reader, retained acquisition,
native content/model/ledger application, completion and named reads. It covers
new and partially acquired claims, retained-body reuse with fresh principal/
query checks, eligibility loss during embedding and after publication,
cancellation, trailing claims, completed retry without provider access,
writer/owner exclusion, pre-acquisition native-scope refusal, target limits and
the shared retry cap. Fresh entirely older claims, including an applied comment
tombstone and multiple versions/correlations, complete after two fixture
eligibility requests with zero body reads, embeddings, prepared rows, native
table-version changes or polling changes. Completed reopen retries requalify
locally and refuse a mixed checkpoint restore. Principal/query/checkpoint/
coverage/policy drift refuses; equal versions still acquire both bodies and
reject conflicting canonical content, and mixed older/equal claims still need
whole-claim acquisition. Select it with
`--test-file tests/test_azure_devops_point_worker.py --allow-explicit-tiers`;
run it separately from the other native packets to retain the bounded deadline.
The existing completion-contract units also cover higher-only selection,
qualified acknowledgement/retry and the distinct strict outcome encoding,
without adding unit nodes or native effects. Four actor-free cases in
`test_point_completion_contract.py` cover the
optional qualifier's three phase boundaries and completed-retry bypass. These
are synthetic-provider/local-native evidence, not live API, native Windows,
ordinary v2 runner, full event delivery or consumer-scale qualification.

`tests/test_azure_devops_point_runtime.py` exercises explicit configuration through
the same native/HTTP fixture. It covers unpinned whole-snapshot selection,
completed local retries, retained-acquisition recovery across fresh composition,
changed queue snapshots, scope/model/connector/client refusal and separate
legacy/point directories including symlink aliases. Missing configuration is
not implicitly initialized. Select this bounded integration packet with
`--test-file tests/test_azure_devops_point_runtime.py --allow-explicit-tiers`.
It does not enlarge required unit CI or qualify ordinary v2 worker admission,
native Windows, live APIs or runtime activation.

The same runtime packet composes `PointQueueConsumer` with actual retained
acquisition, native application and durable completion. It covers exact-scope
FIFO selection, bounded batches and untouched trailing/other-account work,
failure pause, explicit retained retry after reconstruction, and joined
cancellation/drain/stop. A blocked queue-read control proves paused/stopped
admission is rechecked before native dispatch. Lightweight selection and
failure-latch controls remain in `tests/test_point_hints.py`; these additions
do not themselves enlarge required CI admission. Neither packet qualifies
ordinary/default v2 activation, cross-consumer coordination or restore repair.

The same opt-in native runtime packet now hosts the actual ASGI application
with an explicit `PointService` factory and the existing `TaskRunner` loop.
It covers passive promotion, inert/reconstructed admission, exact-scope HTTP
queue routing, ordinary capability refusal, wake-driven named acquisition and
native completion, and retained failure/retry across notification and drain
rollback. Blocked selection and embedding controls prove synchronous stop
admission, truthful drain results and repeatedly cancelled shutdown retain the
executor's actual HTTP client until the runner settles. Invalid explicit
legacy/point overlap refuses before opening clients rather than falling back.
These cases do not start a detached child, enlarge required unit CI, qualify a
live-provider/cross-generation cutover, or enable ordinary v2 advertisement.

The service fixture uses the production configured Azure DevOps executor context.
It checks readiness only for actual missing embeddings, one ensure per model per
execution, and stopping only the engine this context started. Inert opening/closing
cancellation controls use actual off-loop resource factories and joined cleanup,
including loop-wide Task cancellation and preserved context variables. A
two-execution control expires both fixture engines between distinct missing
targets, requires readiness again, and stops each context-owned engine once.
The existing higher-covered service controls require eligibility-only requests,
no readiness, and an entirely local completed retry through a fresh owned
executor as well as the explicit caller-owned API. Seven actor-free cases in
`tools/promotion_unit_tests/test_point_executor_context.py` substitute asynchronous
dispatch and native/provider actors, retaining inert entry, exact-task refusal,
partial-construction cleanup, borrowed-client preservation and readiness-failure
cleanup in required unit CI; they do not claim native cancellation evidence.

The service fixture now selects the production paired executor/qualified-reader
context. Its named read follows actual admitted execution; paused fresh reopen
also qualifies content and an ordered deletion without provider requests, model
readiness, path schema initialization or any file-byte change. A second read
must refuse unknown paths, revoked checkpoints, changed receipts or a different
retained point binding rather than reuse an earlier qualification. The new
read-only path-owner control refuses missing state without creating its parent
and refuses SQLite writes without changing files.
Blocked native reads prove truthful drain timeout and repeatedly cancelled
caller/loop-wide shutdown retain clients until qualification settles. Four
additional controls block an executor-only caller-owned asynchronous exit during
ordinary stop or startup rollback and repeatedly cancel the caller or every
loop Task. Cleanup must finish before the caller receives cancellation or a
subsequent stop can return. Pre-entry cancellation and concurrent stopped callers
remain covered by the blocked native-reader controls. All remain in the existing
opt-in lane.
Ten additional actor-free nodes in the executor-context and
`tools/promotion_unit_tests/test_point_service_binding.py` modules cover shared
binding, mutually exclusive contexts, missing/mismatched/partial selections,
executor-only refusal and read-before-close ordering using substituted futures
and consumers. Required unit CI gains no native, thread, event-loop or provider
actors. Ordinary read routes and activation are unchanged.

Four focused additions in `test_point_service_binding.py` qualify the optional
running point-service declaration: installed qualified composition rather than
callable/factory metadata, complete receipt-scope fingerprint encoding,
paused/active/failure/drain/rollback/stop admission, and missing, malformed,
incompatible or changed-scope requirements. The actual health route body is
executed with inert application/identity owners and JSON round-tripped, preserving
legacy intake/execution meaning and refusing support after peer replacement.
This unit fixture does not run ASGI, threads, stores or an event loop; the
existing opt-in ASGI service packet additionally verifies the real HTTP
serialization, production configured pair and effect-side read refusal.
The pure validator is not wired into an existing client or effectful caller.

The blocked-selection governance control changes the runner's policy to
backoff while selection is off-loop. The final admission callback leaves the
entire task unchanged without provider or executor work; returning to ready
uses the existing runner wakeup rather than resetting point failure state.

`tests/test_azure_devops_point_service_recovery.py` is an explicit T3
filesystem/service packet using the same actual ASGI/runner and synthetic
provider/native fixture. Select it with `--test-file
tests/test_azure_devops_point_service_recovery.py --allow-explicit-tiers`.
The sealed-checkpoint case reconstructs native owners and a fresh client/service,
proves paused startup and dirty-state refusal, explicitly invokes the existing
sealed publication owner, then completes the retained claim without fetching
bodies, embedding or replaying content/vector writes. Repair itself does not
acknowledge the claim or advance polling. The contrasting unsealed-native fault
remains dirty, parked and unchanged after both service and repair refusal.
The superseded-claim cases send multiple older versions/correlations through
actual HTTP intake while service admission is paused. After explicit activation,
the existing runner completes the exact claim with a higher-covered outcome,
two fixture eligibility requests, no body/embedding work, no prepared rows and
unchanged native table versions/polling bytes, including an applied comment
tombstone. The previous completed task remains unchanged. Joined shutdown closes
the actual client; a fresh configured completed retry then needs no client or
provider query and preserves the same projection. Ordinary v2 execution remains
unadvertised.
This adds no production repair path, required-unit admission, process-kill/
cross-generation cutover, native Windows/macOS or live-provider qualification.

`tests/test_native_azure_devops_point_matrix.py` is an explicit Linux T3
filesystem packet, selected with `--test-file
tests/test_native_azure_devops_point_matrix.py --allow-explicit-tiers`.
It composes the actual finite queue consumer, configured acquisition caller,
worker, native point store and named reader with two injected models.
Outside measurement, the existing scoped mutation/index owners prepare
100/10,000/100,000 unrelated content rows, corresponding vectors and path
checkpoints, plus the same number of unrelated canonical ordering records.
The latter are synthetic tombstone history for absent paths, bulk-seeded only
in fixture setup through the existing writer, evidence serializer, scalar
preparation and ledger binding; this is not a production batch application API.
First application, equal-version duplicate, superseded claim and
completed retry must have identical logical counts and measured native query
counts/rows/read I/Os across those sizes, for live content and a comment
tombstone. Whole-checkpoint enumeration is trapped. Native versions remain
unchanged on duplicate/superseded/retry; full native row counts and sampled raw
content/vector/checkpoint bytes preserve the unrelated corpus.
Sampled raw ordering records also stay byte-identical, and the final ledger
contains exactly the unrelated rows plus both selected components.

The packet emits `POINT_NATIVE_WORK` records with Linux process I/O, elapsed
wall/process-CPU time and separately reported setup time. Process bytes include
query-plan diagnostic replay and metadata/queue traffic. Completed retries also
run after reopening owners without replay, with replay and checkpoint enumeration
trapped, identical logical/query counts, no HTTP/embedding and unchanged native
versions. Their `ordinary_completed_retry` records include inclusive per-owner
I/O around fully consumed `to_arrow` queries and scalar-index inspection, plus
per-call read bytes. Representative diagnostic plans retain indexed-query
metrics with fixture paths redacted. These are separate observations: subtracting
replay bytes does not recover ordinary cost because replay can warm caches.
Native row bounds do not certify flat byte cost; the no-replay control still
shows index/query and metadata read growth. OS/process caches are uncontrolled,
and inclusive process counters include instrumentation overhead, not exclusively
physical disk reads or whole-CPU/memory acceptance. Stage counters retain their
existing instrumentation scope; the point checkpoint owner's writes are not
inferred from a zero shared-engine counter. This packet does not exercise
HTTP service intake, replace the
service/recovery packet above, enable ordinary v2 execution, or qualify broader
provider/consumer rollout.

`tests/test_native_azure_devops_point_service_matrix.py` separately qualifies
the existing higher-covered HTTP/service path beside the same three native
content/vector/checkpoint/ordering-ledger cardinalities. Select this Linux T3
filesystem/service packet with `--test-file
tests/test_native_azure_devops_point_service_matrix.py --allow-explicit-tiers`;
select `-k http_supersession` separately from the native consumer matrix to
retain the existing caps.
Initial application and corpus setup are outside operation measurement.
Actual HTTP intake stays parked until explicit service activation, completes
through the governed runner, and closes the joined client. Reopened completed
retry then uses no client or provider request. Content and applied-comment
tombstone cases preserve exact hints, the old completed task, native versions,
polling bytes, full native row counts and sampled unrelated raw records.
Whole-checkpoint enumeration is trapped during the measured operation.

The six `POINT_SERVICE_NATIVE_WORK` records measure the combined service
lifetime and local retry, including diagnostic native plan replay; they are
not exclusive per-phase costs. Logical counts and native queries/scanned rows/
read I/Os must match across cardinalities. Linux process I/O, wall/process-CPU
time and separate setup time are observations, not flat-byte, physical-disk
or whole-resource acceptance. Ordinary v2 execution remains unadvertised.
No new required-unit node, production repair, provider activation or rollout
is introduced; the small service/recovery controls remain separate.

The same file's `test_explicit_client_acquires_and_replays_beside_unrelated_native_history`
adds fresh named-target acquisition and equal-version replay through the actual
`AgentIndexClient.reindex_points`, HTTP receiver, governed runner and configured
two-model native owners. Run its content and comment-tombstone cases separately
with `-k 'explicit_client and content'` and `-k 'explicit_client and tombstone'`
under the same budgets. Each application submits one health read and one required
POST, acquires only the named item revision and comment version, and compares
qualified component content and complete selected vectors with a clean small
reference. Replay reacquires those two bodies but performs no embedding,
identical projection writes or derived maintenance. Reconstructed service
lifetimes preserve polling bytes, sampled unrelated content/vector/checkpoint/
ordering records and complete native row counts.

The twelve `POINT_CLIENT_NATIVE_WORK` records separate application from replay
at all three cardinalities and both deletion states. Logical provider and
native query/row/read-I/O counts must match across cardinalities; full checkpoint
enumeration is trapped. Setup, clean-reference construction and post-round
comparisons are outside measurement. As above, diagnostic query-plan replay
contributes to process I/O; no flat-byte, physical-disk, whole-resource,
live-provider, broader polling/repair or rollout claim follows from this packet.

`tests/test_source_alias_recovery_native.py` supplies one separate T3
filesystem/process control for the canonical-alias A/B/C revert case. Run
`tools/run-tests agent-index --test-file tests/test_source_alias_recovery_native.py
--allow-explicit-tiers`. Five contained workers use one synthetic Git repository
and native store, with inference substituted and engine startup/fetch disabled.
Git and worker launches remove inherited `GIT_*` overrides and ignore global/
system Git configuration; deliberately poisoned fixture overrides cannot create
their redirected paths. Clustering is disabled explicitly, with zero measured
clustering attempts required from every worker.
Both aliases reach A; one stores B; C reverts a file omitted by net A..C.
The stale alias must refuse before acquisition without changing native table
versions, vectors, path checkpoints or source-state bytes. Explicit synthetic
full repair then restores C and removes B's stale vectors. This is native Linux
qualification, not mixed-generation takeover, live-store repair or completion
of the broader source-ownership contract. No runtime or required-CI lane changes.

The exclusive attachment-export consumer packet executes the real export
entrypoint, health-selected command transport, extension registry, provider
dispatch and descriptor-pinned writer with an in-memory filesystem and
substituted credential/IPC edges. It covers unchanged ordinary export,
capability loss, context/incarnation binding, post-read response loss without
fallback, initial private custody, collision/substitution, short/failed writes,
sync/close failure and interruption. It starts no service or child and reads no
real credential or key.

`plugins/agent-vault/tests/test_attachment_export_files.py` separately exercises
the actual POSIX filesystem owner using synthetic bytes in pytest-owned
temporary directories: exclusive pair creation, pre-existing files/links,
unsafe ancestry, a racing second collision, namespace replacement and
descriptor settlement after failures. These filesystem controls are outside
the required actor-free unit admission; they do not qualify Windows ACLs,
privileged execution, an installed Vault owner or real key material.

The actor-free mux-projection packet substitutes native, storage and Git owners
while executing the monitor's real ordering, completed-inventory handoff,
read-only segment view, cooperative cadence and scoped progress cleanup.
It starts no mux, observer or service. Worktrees'
`tests/test_status_monitor_presentation.py`, `tests/test_observation_progress.py`
and `tests/test_worktrees_producer.py` compose the actual collector and producer
seams; continuous installed publication remains a separate native check.
The completed-content case also composes the real segment-cache owner with
fresh, expired, invalidated and refreshed active-row presentation. It retains
the same content label with an explicit stale marker, without renewing fresh
evidence or computing Git during projection. Subject changes, retained cleanup
and retiring owners refuse the advisory copy. The contained Worktrees
presentation and Windows observation-custody files cover the real descriptor
parser, missing/unsupported roster rows and the unchanged hard fences.
Portable private-store creation units select the portable snapshot replacement
path as well as portable creation. Native Windows replacement and ownership
remain in their separate qualification lanes, not implicit unit effects.

The actor-free health composition packet also admits installed Windows
enrollment preview/installation binding, native default normalization,
GUI-environment binding, collection support loss, finite-root result/timeout/
cleanup propagation and exact native request framing. Storage, runtime,
process and scheduler owners are substituted; required CI registers no task
and starts no child. The opt-in
`tests/native/test_health_windows_enrollment.py` packet separately proves closed
installed inputs, actual CLI selection, two calendar cycles, matching no-op,
replacement/rollback, failed replacement with restored dependencies, successor
execution and lease-settled withdrawal. Those native results are not production
hourly publication, carrier delivery or another platform's qualification.

The separately opt-in Machines `tests/native/test_health_linux_installed.py`
packet prepares a closed Linux slot, removes its fixture build inputs, exercises
the normal installed CLI's disabled enrollment/collection/removal, then tests
two accelerated calendar cycles and replacement/rollback through the enrollment
owner with a fixture-only cadence adapter. Installed code is unmodified. Select
it through `tools/run-plugin-tests.py agent-machines --test-file
tests/native/test_health_linux_installed.py --allow-explicit-tiers --allow-host-state
--test-timeout 240 --timeout 600 --plugin-timeout 600` only with separate
fixture-unit approval. Host-state opt-in preserves the explicitly selected native
config and persistent evidence paths instead of remapping them into disposable
runner storage; it does not authorize unrelated host access.
Set `AGENT_MACHINES_NATIVE_SYSTEMD=1`,
`AGENT_MACHINES_NATIVE_SYSTEMD_CONFIG_HOME` to the current user's existing config
home, and `AGENT_MACHINES_NATIVE_SYSTEMD_ROOT` to a precreated private persistent
fixture/evidence directory. The actual user manager must already be running;
production readback must confirm the selected config home in its unit search
path. The fixture never provisions a manager, changes lingering, uses sudo or
modifies an existing installation or unrelated unit.

Each recurring fixture uses two absolute UTC trigger instants and a bounded
interpreter `ExecCondition` lease, so a late persistent trigger cannot collect
after expiry. Actions retain the production oneshot/cgroup/time limits.
Exact unit names, installation identity and expiry are recorded before effects;
cleanup removes/readbacks only that pair and checks runtime-reference release.
Per-case timestamped evidence directories remain outside disposable runner
storage for recovery after interruption; review their `fixture-owner.json` and
`cleanup.json` before the caller removes an exact fixture directory. An
interrupted/failed cleanup remains owned recovery, not automatic deletion.
`tests/test_health_linux_fixture.py` supplies portable calendar and bounded
pending-job controls, plus explicit T2 retained-helper and real-interpreter
expiry checks. Passing those controls, or skipping
the native cases on another platform, is not Linux installed qualification.
Selected publisher-exit recovery, late-start and native deadline/storage failure
qualification is explicit within this packet: a fixture publisher exits after
the first real unit-file publication, then a fresh installed CLI completes the
approved disabled pair or removes it. A stopped persistent timer misses both
finite triggers and resumes as one catch-up collection, not per-trigger replay.
The unwritable-store case requests a real loopback observation before refusing
staging and preserving store bytes. A test-only pre-start child exercises the
unchanged manager startup deadline without modifying installed code, the real
action, its lease or cgroup limits; a startup timeout is not reported as a
completed collection. Each case retains its own result and exact cleanup receipt.
Active-collection overlap, the collector's own child deadline and recovery from
an unconfirmed native-client cleanup remain separate acceptance items.

The actor-free `test_health_composition.py` packet executes the existing domain
age projection, normal report/parser and SVG composition. Substituted storage
and service owners retain stale/unknown evidence, independent unavailable
inputs and unchanged old report selection. It starts no observer, writer or
service. The selected Machines native observation packet separately proves
actual loopback -> confirmed local slot -> normal report/chart, while the
configured measurement/sink packet proves valid telemetry remains usable when
an explicitly selected health store is unavailable. Neither qualifies a native
scheduled job, installed publisher or carrier.

The same packet admits the hourly-envelope validator, write-boundary component
preservation and explicit collection orchestration with substituted clock,
storage, admission and native providers. Current health and historical service
results keep separate absolute hours and one inherited collection budget.
The selected Machines `tests/native/test_health_collection_consumer.py` packet
separately exercises actual retained Dispatch events, private listener,
confirmed slot transactions and report/chart, plus competing native processes
and normal/crash run-lock release. Required unit CI starts none of those actors;
fixture-resolved installation admission is not deployed inventory or scheduling.

The same actor-free composition packet exercises policy-approved `health run`
preview and the shared in-memory transaction planner/writer using substituted
storage, admission and native owners. Approval drift, independent target facts
and late confirmed commits remain explicit. The native collection packet also
executes one approved invocation through a real fixture listener and retained
Dispatch export into both slots, then injects a second-target failure while
preserving the first confirmed commit and normal report/chart. It does not
enroll a job or qualify an installed runtime/carrier.
Interruption controls retain an unknown transaction before writer entry;
in-process cleanup controls recover the original retry owner and partial
result. Native controls additionally exercise the durable fence after CLI exit,
delayed second requests, prompt fixture cancellation and both payload entry
points' refusal to provision a missing one-shot runtime.
Final post-admission interruption retains already confirmed commits and any
outstanding native cleanup owner; pre-plan cancellation fabricates no result.
The native selected-runtime fixture copies the actual early CLI/export closure,
not the unrelated coordinator tree, keeping preparation outside the operation
budget and inside the unchanged test deadline.

The same actor-free packet renders inert Windows/Linux native job definitions
and refuses unsupported platforms or unsafe definition values; it never
contacts a scheduler. Agent Machines' selected `tests/test_health_jobs.py`
packet additionally exercises the normal preparation parser and unchanged
store/payload state. `tests/test_health_job_payload.py` creates fresh private
interpreter fixtures and drives the shipped PowerShell/Bash entries through
missing, preview/apply-only, capable and rolled-back declarations. Unsupported
providers must never execute. `tests/test_configuration_payload_readonly.py`
also covers missing-runtime preparation without bootstrap. Select these with
the managed runner's repeatable `--test-file` and `--allow-explicit-tiers`
options. Bash on Windows is a script compatibility check, not native Linux
scheduler qualification. Actual scheduler registration, two-cycle headlessness,
late wake, deadline/storage and cleanup qualification remain explicit opt-in
gates before enrollment; the preparation packet does not execute them.

The actor-free `test_hourly_contributions.py` packet executes the canonical
service contribution codec and collection policy with substituted native owners
and stage/outcome vocabularies. Exact
source/node admission covers owner/hour/unit/population refusals, delayed native
evidence, missing duration statistics and strict JSON/version compatibility,
plus task-authority preservation, independent namespaces, de-duplication and
unsettled native custody. Bounded source-selection and temporary-file snapshot
cases preserve active/current records under saturated history, reject partial
or oversized suffixes, and retain cleanup inside shared absolute deadlines.
Duration cases call the actual service span adapter and shared statistical
primitives, covering invalid spans, completion-hour boundaries and
successful-only p50/p95/maximum with mixed outcomes, not prebuilt summaries.
It starts no service or native actor. Dispatch's `tests/native/test_hourly_export.py`
separately exercises producer-retained events, selected fixture package metadata
and the normal Machines report/chart. Machines' selected
`tests/native/test_service_report_cleanup.py` retains actual deadline, inherited
pipe, output-limit, UTF-8 and native-settlement controls. Fixture installation
admission is not deployed inventory, installed adoption or activation evidence.

The project-routing controls distinguish the explicit `pr-watch diff` read
from an unknown similarly named command. They exercise only the existing
in-process routing predicate, with exact source/node admission; actual
provider/CLI subprocess qualification remains in the selected plugin packet.

The peer-environment packet reuses the canonical library assertions. Vault
route rebinding substitutes only its native suffix calculation; platform and
checksum refusals remain actor-free. These three units do not load a native
library or start a process. Actual native suffix/environment parity and retained
same-cell invocation stay in the opt-in `vault-activation` portfolio.

Five binding-projection controls in `test_related_acquisition.py` exercise the
actual synthesis body with logical paths and substituted canonical-registry
acquisition. They preserve metadata provenance, knowledge/legacy-worktree
classes and explicit uncertainty without importing the native registry owner
on unconfigured paths. These actor-free models do not qualify real filesystem,
registration, pairing or lifecycle effects; the opt-in native reader portfolio
retains those separate boundaries.

Seven actor-free `test_vault_cache_targets.py` controls admit the original Vault
allowlist validator, declaring-directory path projection, root/group distinction
and fail-closed manifest collection, raw-row accounting, deadline and cancellation
using memory-only streams, plus strict maintenance-owner projection. They perform no
native cache/protection, backend, service or process work. The selected Vault
plugin packet separately exercises real files, CLI wiring and bounded warming;
real Windows DPAPI and installed-client/service qualification remain distinct.

Four additional `test_vault_transport_order.py` controls enter the original
CLI wrapper, transport component and extension-owner method with logical
dependencies. Lost or declined replies cannot re-enter selection, misleading
transport labels cannot replace the captured callable, and maintenance omits
only an unselected default database rather than rewriting explicit null.
These controls perform no native I/O, entry-point discovery or process work.

The runner explicitly preserves full parameter IDs, including on pytest 9.2,
so collection continues to match the exact admitted node inventory.

Packet input readers use bounded chunks while retaining the original byte cap
and overflow sentinel; a tiny file must not allocate the full evidence limit.
`test_hook_demand.py` exercises the original IPC handler with in-memory streams:
completed tool replies and capability-qualified send-only read demand preserve
the same monotonic idle grace. Generation, admission, malformed and expired
notifications cannot renew it or invoke policy. Actual sockets, the final
idle-check/drain interleaving and Windows shell delivery remain in the explicit
Worktrees consumer packet, not this actor-free inventory.
The same in-memory handler fixture covers optional `worktreeChanged` delivery:
current generation/admission accepts the wake, while stale, closed, legacy,
malformed and expired frames neither reply nor invoke tool policy. Associated
application-marker units supply a synthetic marker environment; dependency
evaluation must not discover the test host's identity.
The PowerShell SDK and Bridge resume fixtures compile immutable admitted source
once per test session, then execute that code in fresh per-case module globals.
They do not share module state, results, provider observations or qualification
receipts between tests. Source fingerprints, per-call production coverage,
effect checks and the whole-packet deadline remain independently enforced.
The workflow validator uses PyYAML's C-backed base loader when available and
otherwise the Python base loader. Both preserve scalar strings, including
`on`, booleans, numbers and dates; neither enables object construction.

The eight tool-profile units in `test_related_acquisition.py` use the existing
synthetic acquisition fixture and actual Worktrees repository builder, parser
and native merge. They cover absent/base/exact/null selection, malformed shapes
and exclusion from ordinary portable preferences. Only unrelated acquisition
and PR-deadline owners are substituted. Their existing closed source/import
cohort and production coverage targets are positively admitted; no Git, child,
workspace mutation, tool staging or native launch is represented by these units.
Those effectful counterparts remain in the bounded Worktrees development packet.

The units in `tools/promotion_unit_tests/test_automatic_update_policy.py`
exercise the actual shared automatic-policy function bodies without importing
the native execution owner. Their source AST, strict automatic/manual identity,
queued-policy predicate, optional legacy parser dispatch, independent-cell scope
and actual read-only Manager controls are source-bound in the same packet.
The early bootstrap control binds its explicit addressed root rather than an
ambient default and preserves the mandatory veto with an older policy reader.
Controller discovery is inert in these units; no worker, shell, installer or
desktop actor starts. The separate Manager
`test_installation_maintenance_control.py`,
`test_installation_automatic_updates.py` and production Configuration tests
exercise real TOML persistence, canonical switch-controller effects, payload
delivery, confirmation/cancellation and refresh in private fixtures. The existing
`test_launch_update_requests.py` matrix executes each available native shell
against a synthetic engine, retaining `--auto`, strict unsupported-flag refusal,
single submission and separate no-update behavior. Platform skips are not native
qualification, and the consoleless desktop observer remains a separate opt-in.
Queued launch controls also distinguish the maintenance veto from a software
hold during intentional `--no-update` reconciliation, while borrowed Manager
execution retains each request's selected override, including an empty default.
Real config-writer subprocess interleavings cover source/runtime-source edits
and stale maintenance confirmations under one bounded native lock.
`libs/bootstrap-killswitch/tests/test_mutation_process.py` checks actual
Bash/PowerShell/Python writer lock contention, release and recovery, plus exact
audit-byte conditional mutations. Available Linux PowerShell evidence is not
Windows PowerShell or Windows byte-lock qualification; run the same selected
native controller controls through each supported Windows host separately.
The controller and Manager packets also cover `missing/../hold.json` with an
absent intermediate directory, path-bound confirmation and linked-leaf refusal.
The actor-free automatic-policy controls bind a relative Manager root to the
retained caller cwd, refuse missing/relative cwd for automatic admission, and
keep explicit requests exempt. The durable queue counterpart changes policy
after enqueue and drains from a different directory before synthetic effects.
Borrowed Manager/engine controls retain the caller directory through the second
policy check, including absolute, relative and current-user-home roots, while
restoring the worker's original policy/hold selection afterward. Direct Manager
checks retain their own invocation directory.
The retained lifecycle deadline and guardian-pair units substitute their native
Windows path-owner/file-open boundaries, retaining actual cleanup/deadline and
byte-reader logic. Native ownership and file-sharing custody are not unit evidence.

`tools/promotion_unit_tests/test_komodo_repair_authorization.py` exercises the
repair phase controller with synthetic verified-identity records and the real
common admission owner. It counts one producer and six current resolutions per
completed phase, checks the unchanged individual permit ceilings and retires
only the retained exact handle. Final common completion follows the closed
custody phase and contributes two further current resolutions. It starts no actor and needs no cryptographic
or HTTP tooling. This is work-count evidence, not signature verification.
The separate Fleet Manager authorization tests use real machine proofs; its
opt-in `client_distribution_full` repair matrix retains actual subprocess,
HTTP, original journal, interruption and late-publication witnesses. Advancing
signature/admission/native clocks cover full status and terminal composition
over 30 seconds inside the original selected deadline. Actual installed and
cold/warm adopter qualification remain separate from these synthetic controls.

`tools/promotion_unit_tests/test_git_config_transaction.py` exercises the
canonical Machines Git-configuration declaration, consent digest, pre-effect
refusals, lock identity, rollback receipt and bounded Git adapter with synthetic
file/process observations. Its native file/lock/backup/rollback witnesses use
only the audit-scoped temporary filesystem and start no child actor. The
separate Machines `test_git_config_transaction.py` and
`test_resource_git_config.py` run real Git and the manifest/authority/restore/JSON
and parser boundaries in isolated homes, including exact rollback, stale consent,
competing ownership, backup/verification failure and read-only native Windows
controls. A link fixture skips only when the host cannot create it. These are
synthetic policy/file tests, not live profile application, authentication health,
shared updater consumption, two-machine qualification or deployment evidence.

`tools/promotion_unit_tests/test_gh_account_prerequisite.py` exercises the
canonical Machines account-prerequisite evaluator with synthetic CLI responses
and a substituted owned-process boundary. It checks explicit stored/environment
sources, healthy inactive accounts, malformed/ambiguous/unhealthy evidence,
safe error projection, `--no-refresh`, execution/output bounds and preservation
of unconfirmed native custody.
The separate Machines `test_resource_gh_account.py` covers actual manifest,
authority, resource, restore and JSON integration. Its native companion runs
the real CLI against an empty isolated configuration and contained synthetic
CLIs for argument fidelity, deadline and output limits. These development
witnesses require no live account or profile and do not expand required CI.
They are not sign-in, policy application, two-machine or installed-updater
qualification.

`tools/promotion_unit_tests/test_resume_cli_contract.py` exercises the real
Bridge resume/version declarations, target dispatch and HTTP client against
retained prior parser declarations and synthetic current/prior daemon responses.
Only external transport, discovery,
server/logging plumbing and unrelated entrypoint glue are substituted.
Exact-target cases cover parser refusal before discovery, session/singleton
collisions, ACP/CLI identity and full response preservation, hosting/protocol
fences, unconfirmed responses and no effectful replay. Positional routing and
plain version output retain their compatibility controls; executing-CLI
disclosure is independent of daemon availability. The manifest positively
admits these exact nodes, source closure and production coverage targets.
This is in-process contract evidence, not installed CLI, native conversation,
process-exit, transport availability or deployment qualification.

`tools/promotion_unit_tests/test_retained_acquisition_writer.py` exercises
the real retained writer owner with synthetic journal rows and substituted
writer selection/process responses. It checks original-prefix recovery,
incompatible serializer refusal, missing-binding non-recapture, exact workspace
scope, required lineage error propagation and pre-effect CLI refusal.
The executing-session controls also check capability-gated original-scope
arguments, locked receiving-incarnation refusal and scope reset after failure.
The additional journal control retains the original successor, native identity
and seed through synthetic database responses, with full-sync intent and
replacement refusal. Real stopped-session refresh and post-spawn handoff
recovery are covered by the separate acquisition/runtime packet.
The exact nodes, source and coverage target are positively admitted in the
unit-only packet. The separate Bridge acquisition/runtime and lineage controls
retain actual SQLite and finite source-process effects; their patched build
identity and synthetic ACP transport do not prove installed/native or closed
writer-cohort qualification. Required CI starts no new actor.
The opt-in HTTP-52 capture additionally binds every finite Worktrees fixture
launch to its committed entrypoint and full source closure. A reachable
ordinary-verb-compatible resident receives the legacy control but no required
registration, binding or succession. Those commands reject changed identity,
nonce, project and path. Capture instrumentation is restored explicitly in the
fixture after the real owner environment scrub; production routing is unchanged.
Creation controls in that same actor-free packet distinguish the original
workspace journal from acquisition attempts, retain strict resume and successor
seed custody, and requalify exact-session inspection without writer reselection.
The separate `test_creation_worktree_writer.py` packet covers SQLite schema
preparation, passive refusal, real HTTP negotiation, frontend rehydration,
concurrent replay and registration dormancy. Its finite source-process control
preserves the protected claim and creation nonce through registration, binding
and succession while the unqualified resident remains reachable. These probes
are enrolled in the opt-in HTTP-52 capture, not the required actor-free packet.

`tools/promotion_unit_tests/test_namespace_contract.py` joins the actual
Containers `namespace-list` CLI and `ContainerResolver.list_specs` output to
Bridge's `CliNamespaceResolver._enumerate_once` and `NamespaceAgentInfo`.
Synthetic inventory/configuration/lease/hold inputs and substituted thread and
process transport keep both production endpoints in the same no-actor unit
execution; unrelated command integrations are not exercised. The cases protect
field fidelity, ordered multi-agent and empty rosters, repository fallbacks,
ready/stopped/unknown/draining states, and visible refusal of malformed,
partially invalid or schema-drifted JSON and failed provider enumeration.
The actual CLI must emit no success JSON on failure; Bridge must neither cache
nor accept that result as an empty roster.
This does not qualify native process transport, task/join ownership, Docker,
installed runtime compatibility or either provider's other operations.

Complete-source units in `test_complete_source.py`,
`test_complete_source_publication.py` and `test_source_objects.py` under
`tools/promotion_unit_tests/` use synthetic blobs, Git protocol responses and
release metadata. They prove full-tree reconstruction, immutable generation
bindings, fresh exact-subject admission and publication refusal; no Git
storage, network or child actor is used. Separate controller contract tests
inspect the proposal's prepare/attest/publish/PR ordering. They are not packet
inputs: independently owned Main workflows need not match a Dev proposal.

The separate `tools/test_complete_source_native.py` witness is opt-in:
set `COPILOT_EXTENSIONS_SOURCE_ARCHIVE_INTEGRATION=1` and run that file through
bounded development validation. It creates a fresh temporary Git repository
with export attributes, executable and symlink blobs, and actual CRLF PowerShell
and LF shell checkouts, then verifies both source profiles reconstruct the
original Git bytes without rewriting those checkouts. It is not enrolled in required CI
or the unit-only promotion packet, and does not prove live release publication
or Main activation.

For commit-bound qualification, use the pinned raw-object reader in
`tools/promotion_source_archive.py` and its complete-source archive verifier.
`.gitattributes` intentionally gives `.ps1` files CRLF checkout bytes and `.sh`
files LF, including in a WSL checkout; Git's normalized blobs are a different
representation. Compare a snapshot's complete inventory, modes and bytes with
the selected Git objects, not raw working-tree files. Do not normalize a
checkout, change Git settings or weaken byte verification to reconcile them.
Working-tree cleanliness is a separate admission question. An ordinary
`git archive` may also apply export attributes, so it is not a substitute for
the existing complete-source reader when every tracked blob is required.
Run Git-object acquisition on the source-owning OS. A consumer on another OS
receives the canonical archive and inventory and verifies them against the
pinned tree with `verify_tree_archive`; it need not open the producer's Git
directory over UNC or add a `safe.directory` exception. Byte verification does
not transfer execution authority: source preparation and a native test attempt
retain their separate resource owners and admission limits.

The three retained-input cardinality/remapping controls live in
`tools/promotion_unit_tests/test_installer_retention.py` and are shared with
the on-demand dependency-policy suite. They exercise the real retention
transaction with synthetic files inside the packet's owned temporary root;
only UV settings/executable selection and native privacy/path adapters are
substituted. They prove one comparison per overlapping file pair, remapping
work independent of metadata scalar count, and preservation of nested native,
URI and escaped paths. Native privacy, installer subprocesses and real package
construction remain separate development-suite controls.

The exact-profile wheel cases in
`tools/promotion_unit_tests/test_runtime_profile_wheels.py` inspect complete
synthetic ZIP/RECORD bytes in memory, including executable-looking payloads
that must never execute. They cover actual metadata/digest disagreement,
closed-set refusal, inclusive closure-wide byte budgets, malformed archives,
mutation during inspection and preservation of first-party generator checks.
These units qualify the repository-only byte verifier, not an approved feed,
real CPU/accelerator closure, installed constructor or production reuse receipt.

Portable preservation units substitute synthetic file reads/replaces for the
Windows native shared-handle adapter. The registry packet runs its original
FIFO refusal assertions with a synthetic FIFO stat result instead of creating
a platform-specific FIFO. Original library native tests remain unchanged and
outside this packet; neither native rename sharing nor FIFO creation is
qualified by these unit adapters. The effect observer and zero-skip rule remain
unchanged on Windows and POSIX.

`tools/test_runtime_profile_bootstrap.py` separately runs a real fresh caller
with `-I -S` and an import guard denying `packaging`. The builder's public
filename parser and first-party wheel inspector must both work without that
caller dependency. Runtime PEP 440 validation still uses the runtime tooling's
declared `packaging`; no package is installed by the parser. Run this native
child check under the bounded development supervisor, not the no-actor packet.

`tools/promotion_unit_tests/test_core_profile_candidate.py` admits the core
profile producer's exact-manifest, external-pin, metadata, root/extras,
reachability and target decisions with actual wheel bytes. Only retained
custody is substituted at its existing owner boundary. The separate
`tools/test_core_runtime_profile.py` suite exercises real retained files and
the producer CLI, including an independently launched child without ambient
repository import paths and no-clobber output. That child belongs outside
the no-actor packet; candidate assembly qualifies no feed or release approval.
The same controls cover additive index composition, preserving previous
profiles/source/artifacts, duplicate refusal and exact new manifest bindings.
The native-facing suite additionally runs `--artifact-index` through the
existing artifact-set validator; the emitted subject is still not approved.

`tools/test_core_native_delivery.py` checks the combined source projection,
retained wheel and material custody, refusal paths and candidate delivery.
Its native integration uses a disposable Git source, a selected native lock
and a local TLS acquisition feed, including deep Windows output paths; it
skips if Git or UV is unavailable. Separate controls verify that selected-lock
mode does not resolve, while an inspected held pool resolves only offline and
then uses the same guarded feed. They exercise the actual pool CLI, altered and
malformed pool refusal, retained local file identity, first-party exclusions
and an explicitly restricted redirect that must not be contacted.
`tools/test_core_native_delivery_index.py` also checks the optional combined
delivery/index handoff, exact release-state binding, input mutation during
final guarded verification and the actual CLI. It does not authenticate the
input index or approve the changed subject.
`tools/test_core_release_inputs.py` exercises the existing source-release
discovery and core attestation hand-off into the producer, including missing,
untrusted, oversized, changed and unsafe inputs. Its release service and
attestations are controlled fixtures; they do not approve a profile. Its
reconstruction cases compare the original core ZIP with retained delivery
wheels, exercise held-subject attestation, and reject mismatched or over-budget
inputs. The actor-free packet separately checks canonical member ordering and
early refusal of unselected reconstruction inputs.
`tools/test_core_release_delivery.py` connects those retained inputs to the
real native producer using a committed Git fixture. It checks source identity,
foreign Git selectors, bounded failures, material and release-input custody,
staged-output integrity, no-clobber publication and sanitized CLI timeouts.
The admitted actor-free `tools/promotion_unit_tests/test_core_release_delivery_contract.py`
separately covers committed release-state selection and publication ordering
with substituted Git, intake and producer effects, plus timeout sanitization.
`tools/test_core_native_pool_index.py` injects an unlisted wheel during the
real offline resolver call and verifies it cannot change the selection; it
also checks deep Windows pool inputs and bounded, private failure diagnostics.
`tools/test_parallel_artifact_hash.py` checks deterministic bounded parallel
source hashing and settlement after a worker failure; the core producer still
revalidates source changes before exposing a delivery.
`tools/test_core_guarded_feed.py` exercises the opt-in guarded-feed CLI and real
UV against local TLS fixtures: transitive selection, seasoning, withdrawn files,
invalid historical tag and native-compatible candidate parity with UV,
single-project histories above the offered-candidate cap, bounded multi-project
indexes and retained unsafe/tag-budget refusal,
configured-feed redirects, credential isolation, explicit redirect refusal,
late index and source rechecks, target-incompatible metadata churn with
compatible candidate and malformed-record refusal controls, retained inputs,
one-download selected wheels, tampered retained bytes, shared budgets, sanitized
admission refusals and Windows owned-worker timeout cleanup. Actor-free
projection, candidate-witness, recheck, safe resolver-stop and isolated-worker
deadline controls (including pre-launch expiry) live in
`tools/promotion_unit_tests/test_guarded_core_contract.py`.
`tools/promotion_unit_tests/test_guarded_request_diagnostics.py` drives the
real acquisition request normalizer with a substituted opener, derives
index/wheel stage from retained owner code identities, checks recorded numeric
causes and the existing connection-reset retry count, and rejects sensitive or
unbounded fields. Legacy and detailed resolver refusals round-trip through the
actual worker JSON writer and parent reader in process; unrelated or late
worker failures retain their existing opaque category. These controls do not
probe a feed, launch UV or establish a historical cause.
`tools/test_core_public_feed_native.py` compares real local-TLS producer outputs
across separate machine-local keyed identities and source containers, and checks
that credentials or a mismatched feed are refused before any feed request.
Actor-free controls in `tools/promotion_unit_tests/test_core_public_feed.py`
cover stable anonymous inputs and refusal of credentials, unsafe URLs and
changed source policy.
The fixture excludes inherited Git selectors, and Linux projection refuses
the active Manager wheel mapping rather than silently changing its origin.
The fixture feed and source do not qualify a production feed, release or
installation.

The reviewed [promotion burndown](../../efforts/active/dev-branch-release-pipeline/promotion-burndown.md)
supersedes the historical full-suite promotion requirement below. Source CI
and the independently governed Main control consume the unit-profile contract.
A local packet result alone does not qualify Main or prove candidate reuse.

Source CI resolves impact and, when selected, executes this packet within one
hosted job, parallel with source guards. Narrative-only PRs do not install test
tooling or run units. Pushes leave release-unit execution to promotion and
omit the unit job before runner allocation or checkout; the independent source
guards still run. Manual CI and unknown event types allocate the unit job and
select units conservatively. The required
aggregate checks both job results and the real unit step outcome, so a skipped
selected step or an absent/invalid selection fails rather than becoming a
success-shaped result.

The report-only marketplace-isolation inventory remains in push/manual source
CI. Omitting its duplicate PR execution removes no test or strict policy gate.

The checks job uses a separate conservative pinned-diff selector for the full
source AST scans below. Known narrative PRs and changes limited to direct
Python files in `tools/promotion_unit_tests/` omit these scans: none of the
scanners consumes those inputs. This does not omit the unit packet. Other
paths, nested/lookalike packet paths, production, scanner/selector/workflow
source, allowlists and mixed changes retain the complete scans. Empty evidence,
pushes, manual and unknown events also run them. Diff/encoding/admission errors
fail the checks job instead of emitting a skipped-success selection. All other
guards, including the ungated workflow-policy guard, remain unchanged.

Selected AST work runs through `tools/run-source-ast-guards.py`: one worker
per scanner in its `GUARDS`, each with a 300-second deadline. The runner joins
every scanner and emits its complete labelled output in fixed order; a failed
exit, missing interpreter or timeout fails the step. The six-minute step and
ten-minute job budgets remain bounded, with no additional runner job or cache.
Native subprocess regressions live in `tools/test_source_ast_guards.py`; they
prove real process overlap and joined failure diagnostics rather than
admitting process effects into the unit-only release packet.
`tools/check-lifecycle-receivers.py` fails closed unless each declared
lifecycle argument has an allowlisted receiver shape.

The asyncio scanner still reads and parses every selected source file. Each
mode enumerates matching calls once in breadth-first order and builds a parent
map only for files containing those calls. This changes no file selection,
handler classification, diagnostic ordering or read/path-error behavior.
`tools/test_check_asyncio_timeout_handlers.py` covers both verification and
listing, including no-call files and invalid inputs.

`tools/run-promotion-unit-tests.py` executes every case collected under
`tools/promotion_unit_tests/` in one Python process with coverage; see
[pipelines](../pipelines.md) for selection and in-file exclusions.
Coverage consults the test-context switcher only during each case's call phase
and disables further context queries as soon as the test frame enters `|call`
(or when the call phase finishes), recording the same per-test contexts without
querying post-call pytest frames. On Linux, when synthetic temporary storage is disjoint
from the checkout, the effect audit fast-paths clean paths inside per-test
temporary subtrees (falling back to full canonical resolution for any subtree
that receives a symlink, hard link, or tainted rename, any `.`/`..`/repeated-separator/
`.git`/`.pyc` path, or any non-temporary path) and caches already-admitted
immutable canonical checkout reads; Windows and macOS retain full canonical
resolution on every audited path. Candidate coverage
correspondence is validated in place (`validate_projection`) without deep-copying
raw coverage when no explicit `development_projection` is attached, and
`coverage.json` is serialized and hashed once.
Release-helper actor fingerprinting copies only AST branches affected by the
empty type-parameter normalization. It uses the same canonical dump and
leaves the inspected tree, nonempty type parameters, and pinned digests
unchanged.
After pytest returns and the effect guards are off, a commit-bound run
recomputes each read file's statement analysis from the recorded lines. On
Linux and macOS, up to eight freshly spawned worker processes parse the files;
Windows parses them in the runner's process. Each worker returns the same
`Coverage.analysis2` result for its files, and the runner keeps the original
file order. These post-run workers execute no test and are outside the
effect-guarded packet.
The Driver connector-selection packet substitutes storage and native execution.
It exercises explicit launch binding, old/new capability selection, unchanged
defaults, provider rollback, immutable retained choice and actual child
environment construction without a process, socket or service.
The existing selection case additionally executes seven fixture-only controls
of Core's actual staging command-root validator with its canonical native argument
options. They retain split/equal
plugin-directory syntax, selected manifest identity and refusal of missing,
duplicate, substituted or option/positional-hidden roots. The adapter exports
the existing hash-bound staging module; it does not import the
launcher runtime or create a Host. The ordinary launcher suite separately
checks refusal before staging or native process creation.
The separate `plugins/agent-remote-driver/tests/native-connector.test.mjs`
controls exercise the actual entrypoints with a synthetic SDK, shared adapter
input ownership, startup/auth-wait, takeover and unknown-send refusal.
The headed-adapter controls retain the send reservation across asynchronous
loadout checks and refuse takeover or cancellation in either validation
continuation, with zero native sends or aborts for cancelled pre-dispatch input.
Interruption controls retain the shared input slot through abort, ACP acceptance
and idle, and preserve loadout, takeover, auth, binding and unknown-outcome fences.
ACP cancellation uses that same validated path. Discarded queued input settles
only after confirmed send acceptance, successful abort and root idle, whether
idle arrives during or after abort; discarded source reservations do not linger.
Native-send and launch-seed interruptions also retain the slot through root
idle, preventing a predecessor's delayed idle from completing the next ACP turn.
Close, error, takeover and auth freeze settle outstanding interruption waits,
including an unacknowledged abort, without dispatching replacement input.
The actual composed Bridge inbox also interrupts an active native turn through
that same adapter before delivering its message, without a second SDK join.
It also verifies that a preceding Bridge input cannot start the queued ACP
prompt, emit predecessor output to it, or complete it before its own consumption.
The staged
entrypoint fixture also supplies a wrong observed loadout and requires zero
native inputs and no fallback join.
`test_sdk_compat.py` separately checks immutable legacy/composed staging.
It also imports a retained compact export in an isolated interpreter after
removing its construction directory and stages both connector variants from
that archive, so source-checkout resources cannot hide a missing export member.
These controls do not establish native CLI plugin precedence or installed
extension migration.
The watch-transition controls exercise the actual prepared and Windows sealed
receivers with inert storage and lease owners: complete version-1 origin
preservation, current writer admission, physical-topology refusal,
final-publication races, uncertain acknowledgement and unchanged version-2
retry. Phase-progressed sealed inputs retain their actual prepared origin,
including an existing staged seal, without an invented v1 sealed receipt;
origin/current-field conflicts refuse before custody. POSIX sealed records
refuse without retroactive domain evidence.
Native inode, installation and durability qualification remains in the plugin
packet; `tests/test_watch_sealed_recovery.py` covers the Windows receiver.
Ten namespace capability controls use the actual Bridge namespace decoder
and shared declarations with substituted provider bytes. They preserve true,
false, null and legacy omission and reject numeric/string/container values
without a provider process, socket or actor. The separate Bridge
`tests/test_catalog_worktree_capability.py` packet exercises actual cached
HTTP/detail consumers, names/aliases, malformed-source last-good retention
and provider rollback. Passive capability does not replace dispatch admission;
neither packet establishes installed adoption or runs a live provider.
Two `stage-ref` controls in `test_namespace_contract.py` exercise the real CLI parser and version 1 receipt with substituted file and driver operations. Success publishes the expected identity, path, size and digest. A verification failure exits without a receipt. The plugin suite separately tests file and driver behavior.
The create-only attachment controls in `test_vault_attachment_import.py` execute
the actual import-owner, CLI-dispatch and backend bodies with inert storage,
lock, transport and temporary-file owners. Collision, failed/unknown creation,
partial attachment outcomes, old-service refusal and unchanged legacy force
behavior remain distinct; no database, key, service or process is created.
The same packet composes the actual sender and extension registry to verify
health-selected single-attempt mutation routing: lost replies and exceptions
never reach another transport, unsafe legacy callbacks receive no private
payload, owner changes/rollback cannot hide unknown outcomes, and selected
native/extension connectors survive rebinding without reuse or rediscovery.
Service dispatch separately refuses missing/mismatched incarnation bindings
before backend access.
Command-to-sender controls also refuse Windows-source/changed selection before
private payloads and reject database/group/vault overrides at the bound sender.
The plugin's separate `test_attachment_import_files.py` source packet exercises
POSIX ordinary-file custody using synthetic non-key bytes. Neither packet
qualifies a live credential owner, native key pair or privileged materializer.
Seven Vault read/transport units execute the actual `read_credential` and
`send_command` bodies with substituted context, discovery, extension and native
owners. Preferred extensions retain authority even with invalid endpoint state;
when they decline, unusable or absent required advertisements cannot reach legacy dialing. The
reader must require discovery on both readiness and read, while old strict
callers keep their existing default. These actor-free units start no service,
socket or child and do not qualify installed transport or credential handling.
The plugin's discovery packet retains separate real-record/runtime controls.
The packet lives in `tools/promotion_unit_tests/`, independent of mixed
integration test modules and their conftests. The manifest binds source and
test bytes, the expected parameter nodes, production coverage targets and a
whole-packet budget. Any missing, duplicate, unexpected, failed or skipped node
or phase rejects the result. One pytest directory collector visits only admitted
files, once each in manifest order, without repeated sibling-directory scans.
Thirteen retained-metadata epoch controls in `test_retained_metadata_epoch.py`
exercise same-native adoption, excluded predecessor namespaces and historical
recovery receipts, corrupt lineage refusal, unchanged birth/handoff resolution
and qualified import inputs. They load the data-only lineage/import owners
without process, database or native actors. Real HTTP, database commit/restart
and independent-process controls remain in the selected Bridge integration
portfolio; unit success does not qualify native execution or installed adoption.
The catalog correspondence controls also bind the canonical catalog declaration
and eleven templates as exact, hashed data inputs. These registered data paths
cannot be selected as test nodes or Python coverage targets; an unregistered
template or changed input still rejects admission.
An exact node whitelist deselects other cases before execution and restores manifest
order. Missing or duplicate admitted nodes reject collection before execution.
The guard's thread-free nested-open/refusal control belongs to this packet.
Its actual same-name/different-directory thread interleaving is instead
`tools/test_promotion_unit_effects_native.py`, selected with the pure effect
controls by `unit-effect-guard-native.yml` on Linux and Windows. That separate
120-second contained lane requires the real interleaving case without skips
and verifies sandbox settlement. It does not relax ordinary thread-start
refusal or re-run the unrelated installer-native matrix.
Nine execution-acquisition controls in `test_related_acquisition.py` exercise
the original selection and absence paths, retained config with failed
acquisition observations for optional source/presence failures,
suppressed registry failures, self-restoring callbacks and argument-time
rebinding, including an opaque absent-registry fallback with a self-restoring
resolver. Synthetic source, resolver and registry boundaries retain probe
order and call counts without actor effects. Full reports keep their opaque
execution-owner frontier; these controls do not qualify machine-registry
acquisition completeness, reuse or installed behavior.
Eight machine-registry controls in the same packet borrow parser, merge,
normalization and config-source boundaries. They check original acquisition
order, alias filtering, type-only fatal/suppressed failures and selected callback
identity through self-restoration or argument-time rebinding. These actor-free
controls do not qualify delegated document/config-source frontiers or reuse.
The plugin's `test_machines_yaml_location.py` separately exercises the real
file/parser/merge/report path and empty/overlay cases; execution-identity
fixtures retain an explicit registered knowledge-path boundary.
Fourteen original config-source controls use the real selector with synthetic
Git, machine-root, state-root and file boundaries. They preserve registry versus
ordinary precedence, default-root fallback, fatal exception types and negative
native-probe uncertainty without calling the separate diagnostic reader.
Same-globals, nested-request and self-restoring replacements retain uncertainty.
The registry consumer retains its selected source callback across argument-time
rebinding.
Two real-file registry consumer cases separately prove one selected document
read and one state-root call, including a self-restoring source callback; these
are contained plugin tests, not actor-free required CI. Deeper child frontiers,
stable witnesses and memo consumers remain unqualified.
The runner selects pytest's `parametrize_long_str_id_strategy=legacy` to
preserve the manifest's full-value parameter IDs across pytest 9.1 and 9.2.
This keeps exact node admission; it does not truncate, rename or omit long
parameter cases when the framework's default changes.
Admitted Python sources are precompiled once into the private packet directory
using Python's hash-checked bytecode format. Imports still validate source bytes;
per-case modules and globals remain fresh, and source verification before and
after execution is unchanged. Bytecode preparation and cleanup share the same
whole-packet budget.
Its actor-free PowerShell SDK controls compare Windows physical-path spellings
through a synthetic resolver boundary, including DOS/UNC aliases and unrelated
roots. Native path reads and concurrent first publication remain separate
integration controls.
The portable lease ACL and first-touch call-boundary controls remain in
`tools/promotion_unit_tests/test_windows_lease_acl.py`. Actual POSIX kernel
lease acquisition, fresh mode admission and existing-mode preservation live in
`libs/versioned-runtime/tests/test_runtime_lease_privacy.py`; the Linux
source-build `overlap` job runs all three native cases. They are not admitted
into the actor-free packet and are not represented by skipped unit outcomes.
`test_materialized_local_sources.py` supplies bounded synthetic closure controls
for missing/editable/escaping local sources, literal conditional paths, standalone
manifests, and root/nested requirement declarations. Real Git promotion and
native symlink/aliased-parent controls remain in the existing integration suites.
The runner rejects process, network, native-loader,
Git-storage, thread and sleep effects, including attempted effects caught by a
test. Test writes are confined to synthetic temporary storage.
Packet JSON rejects nonfinite numbers during decoding, including nested values
and exponent overflow, without serializing another evidence-sized buffer.
Local packet and qualification reads use at most one-MiB input chunks instead
of reserving their full file allowance for every small source read. The existing
file-boundary regression retains full-size archive/readback coverage and checks
small-file allocations and growth across the unchanged byte limit.
The retained client-resource units substitute fixture-confined artifact handles
and directory identities at their native boundaries. Resource framing, hashing,
path checks and retention remain real;
these units do not qualify Windows read-sharing fences.
Guardian cleanup checks its operation-owned module namespaces while preserving
pre-existing modules; legitimate lazy standard-library imports are not treated
as leaked private modules.
The existing local-launch boundary fixture loads the core-owned native
value-option table and Worktrees re-export through restored synthetic package
namespaces. Both source files are explicitly hash-bound; moving the table does
not add unit nodes, coverage targets, application imports or actor permissions.

`tools/promotion_unit_tests/test_cell_installer.py` admits the original thirteen
actor-free Machines release-payload and watchdog controls. The owned process
runner and fingerprint thread executor are substituted at their actor boundaries;
canonical file selection, framing and hashing still execute. It excludes the original module's real Linux
descendant-retirement test. The separate snapshot-provenance suite exercises
actual POSIX payload replacement during a held provisioning lock, both adapters'
copy-before-publication checks, and a native PowerShell cell-lock deadline on
Linux. These process tests remain outside promotion units and do not establish
Windows Job or desktop qualification.

Release-helper qualification additionally resolves the canonical repository
import closure from controller-discovered commands and registered executable
build inputs. Candidate verification includes both the preserved Main control
and its development recipe. Every release-tool decision module must be enrolled
and have positive test-call hits inside executable decision-function bodies;
hash binding, module initialization or import-only coverage cannot substitute.
The native C source
is an explicitly admitted data input, including source-bound materialized
copies, never a selected unit or Python coverage target.
`test_release_helper_contract.py`, `test_release_helper_decisions.py` and
`test_release_build_admission.py` under `tools/promotion_unit_tests/` exercise
the admission, reuse, materialization, resource and native verification rules.
Compiler, Git transport and setuptools superclass actors are substituted only
at their boundaries. These tests do not qualify real compiler/native execution.
Static build admission inventories each current source directory before probing
possible trusted-tool shadows. Focused controls retain module, package, native
extension, dangling-link and native case-alias refusals, fail closed on an
unreadable directory, and detect a newly added shadow on the next validation.
The minimal clean fixture has a bounded probe count rather than one filesystem
lookup per stdlib name and suffix.
The effect observer resolves a low-level open once per operation, forwards one
captured `PathLike` spelling and clears its operation context on refusal or OS
error. Directory-descriptor targets are resolved again on every later open;
no cross-operation path or authority cache is introduced.

`tools/test_release_controller_contract.py` uses the recorded development
proposal for source-contract tests, even inside generated Main with an
independently preserved controller. Its explicit-path tests never substitute
that source recipe for the supplied Main control. It checks
immutable Main/bootstrap and admitted-source/helper selection, the existing
signer qualification dependency, required CLI inputs and complete-source
producer/attestor/publisher ordering. The PR-time compatibility guard reports
live Main separately from prepared compatibility; a source-only pass does not
activate independently owned Main controls. Warning-only migration applies
only to the explicit legacy pinned-helper controller. An already source-coherent
Main that lacks a required input fails before a source merge.
Invocation regressions isolate repeated calls and exclude inputs mentioned only
by comments or unrelated commands; the current indirect promoter is tested with
its own base argument array, not the composition step's arguments.
The command-line compatibility regression also supplies a helper used only by
Main, proving that active Main is checked against its own implementation
inventory. File-loader regressions retain imported-alias provenance through
lexical scopes and shadowing; a renamed dynamic import is not qualification.
File-loaded decision bodies outside `tools/` also require positive call
coverage, including bodies visited before their dynamic edge is discovered.
The native build `exec` exception admits only its exact source-bound load site
and declared input bindings; an additional executable load is not exempt.
Captured helper calls are refused rather than silently borrowing a later
invocation's arguments. Literal helper-path assignments and the supported
runpy heredoc trampoline remain distinct supported forms.

Use the bounded test supervisor around:

```text
tools/run-python tools/run-promotion-unit-tests.py --source-sha <full-source-commit> --output-dir <new-evidence-directory>
```

For explicitly selected native Windows qualification, add `--windows-native`
and give the bounded supervisor an eleven-minute outer deadline. This selects
the distinct `copilot-extensions.windows-native-units/v1` profile with a
ten-minute whole-packet budget, including preparation, coverage and verification.
It preserves the exact development inventory, coverage and effect restrictions.
It refuses non-Windows and composed-candidate execution. It also needs an
explicit `--manifest`: commit-bound (derived) runs have no development inventory
to widen, so the runner refuses `--windows-native` without one. The ordinary command,
required PR CI and promotion remain limited to five minutes; their packet
consumers reject the native profile. Portable native-packet inspection requires
an explicit `verify_packet(..., allow_windows_native=True)` opt-in.

The exact-node packet uses pytest 9.1.1 in both PR and promotion CI so an
unreviewed framework release cannot silently change admitted collection IDs.
Upgrade that framework only with collection/packet qualification; never relax
the inventory check to accept whichever nodes a new version happens to collect.

The command requires the supported `pytest==9.1.1`, `coverage>=7.7`, `packaging` and
`PyYAML` test dependencies, matching the source CI/promotion jobs.
On Windows, pytest's existing Colorama console adapter is initialized before
unit observation starts. Unit-side native-loader attempts remain rejected;
`tools/test_promotion_unit_windows_io.py` exercises that distinction in a fresh
native process outside the admitted unit packet.
Actor-free POSIX watcher controls supply their synthetic signal constant along
with their mocked OS calls, so collection/execution does not require the host
platform to expose POSIX-only signal constants. This does not qualify native
POSIX process retirement on Windows.

`tools/promotion_unit_tests/test_manager_activation.py` exercises the actual
Manager activation acknowledgment validator without processes or sockets.
Its seven exact nodes accept only the selected incoming generation's startup
or already-ready acknowledgment, and reject predecessor, integer-success,
failed-start, absent-predecessor and wrong-route replies. The existing packet
adds its source/test hashes and production call coverage without changing
actor restrictions or the budget. Real passive readiness and one-way
publication remain in the Manager adapter and native acceptance lanes.

`tools/test_promotion_version_allocation.py` exercises actual Git composition
from landed Main: unlanded aliases do not change versions, dependency/checkout
changes retain distinct source content, exact retries preserve the candidate,
and a newly landed Main version advances the next changed plugin normally.
Its Chat cases also compose first-release and Main-seeded standalone versions
through the real promoter, retain every enrolled Chat Python input byte, and
prove that an actual candidate code mutation still fails the unchanged
equivalence verifier. Source-removed Chat wheel tests separately exercise both
the source version and a different promoted metadata version on native hosts.
It also proves a malformed unrelated plugin-version alias cannot block source
composition; current-source tag and artifact validation remain independent.
Run this existing development cohort under the bounded supervisor, not
unit-only promotion. The retired reservation-selector units are not admitted
after removal of that selector; all other unit identities and bounds remain.
Open-flag cases use semantic node IDs rather than platform-dependent constant
values; the descriptor mock preserves an opaque extra bit without requiring a
POSIX-only flag on Windows.
Their interpreter environment must live outside the checkout: dependency
sources inside a repository-local venv are correctly treated as unadmitted
local imports. The runner scopes pytest collection to the declared source root
as well as selecting exact nodes; unrelated ancestor directories are not
collection inputs, including on mounted filesystems.
It emits a profile-bound `unit-proof.json` and contextual `coverage.json` from
that same execution. It neither starts general plugin suites nor widens
selection on unknown inputs. Enrollment changes require review of the exact
test/import/fixture closure and refreshed declared hashes; tier labels and
test names alone do not establish eligibility. Real-Git, installer, native,
multi-process and end-to-end cases remain source-preserved for periodic
containerized validation, not fallback promotion tests.

Coverage preserves file/line/context attribution directly from coverage.py.
Call contexts start at the actual Python test-function frame and end when it
returns; observer/reporting bookkeeping cannot keep a completed call active.
Redundant per-function/class expansions are intentionally omitted, not unit
outcomes or line evidence. Candidate packets also omit the redundant stored
development projection: qualification reconstructs it from the complete raw
hits and verified byte-bound mapping. The qualification cases cover both this
form and legacy expanded packets, including refusal of missing/forged mappings,
unknown contexts and altered stored projections. Packet verification retains
the 192-MiB per-file evidence bound and requires every admitted unit to
contribute production call coverage.
The runner applies `promotion_unit_packet.py` to its actual three-file output
before returning success. An in-process adversarial collector fixture proves
that a passing assertion without production calls is refused by both paths;
synthetic packet fixtures alone are not collector acceptance.

The explicit `source-units-v2` candidate receipt reuses this execution only
after immutable Dev/candidate byte equivalence and independent provider
run/attempt/job/upload/archive checks. Main's metadata-only CI supplies no test
proof. Historical `legacy-ci-v1` verification remains separate and is never an
implicit fallback for missing unit evidence.

`tools/promotion_unit_tests/test_legacy_version_evidence.py` independently
protects that historical raw-source boundary: stamped version-only changes,
code or newline drift, relabeled hashes and post-test source rewrites remain
refusals. Identical source bytes remain reusable. These unit controls do not
claim that raw-Dev execution qualifies a transformed candidate; candidate-first
execution and attributable coverage retain their separately owned implementation.

For the composed-candidate controller proposal, invoke the runner from the
imported frozen candidate, adding `--development-root <immutable-Dev-checkout>`
and `--candidate-tree <full-frozen-tree>`. These arguments are a pair. The
runner validates the original Dev inventory, derives the candidate-specific
manifest without adding test nodes, and observes the composed import closure.
Declared uv vendor copies are admitted only for already-admitted origins and
must match their composed canonical bytes.

Candidate packets retain the same three filenames but use
`copilot-extensions.promotion-candidate-units/v1` and require explicit
`candidate-units-v3` qualification. `coverage.json` preserves raw candidate
`files` and adds `development_mapping` plus `development_projection`. The
packet verifier recomputes both from authoritative Dev and candidate bytes;
self-declared hashes or path relabeling do not qualify them. Version-stamped
statements and unsupported/generated regions remain explicitly unattributed.
The projection retains per-copy hits before combining mapped Dev coordinates
and never claims branch/function coverage or raw-Dev execution.

Focused regression files are `test_candidate_units.py`,
`test_frozen_candidate.py`, `test_development_map.py` and the v3 cases in
`test_qualification.py` under `tools/promotion_unit_tests`. They use synthetic
bytes and mocked Git/provider boundaries. `tools/test_promotion_candidate_workflow.py`
separately checks the real controller proposal's dependencies and explicit
profiles outside the packet; it is not a second runtime test gate. Actual composition/transport exercises belong
to bounded development validation, not the required in-process unit packet.

Prepared-controller rehearsals in `tools/test_promotion_merge_wait.py` and
`tools/test_release_publication_boundary.py` select the declared v2 or v3 unit
profile and dependency graph explicitly. Stage the controller together with its
matching `ci.yml` and admission workflow when testing a historical snapshot.
The existing bounded process-tree supervisor contains those local rehearsals;
they do not become additional promotion or required-PR test dependencies.

The coupled source-checkout, artifact-validator and readiness-clock regressions
also follow the frozen path. Git-based Windows development fixtures need a short
private scratch root and explicit short pytest base directory; deeply nesting
their synthetic Git stores below a worktree can exceed Git's path limit.

Source PR CI has a separate exact-input reuse boundary in
`tools/ci_pr_unit_reuse.py`. It binds the current source/merge/base, workflow,
manifest/source closure, hosted image, Python identity, actual installed
distribution file bytes and sealed child environment before looking up prior
proof. A fresh PR child gets only the declared noncredential environment plus
fixed Python isolation settings; GitHub event IDs, credentials and unrelated
ambient variables are not unit inputs. Toolchain binding is bounded, and the
read-only provider search has an eight-second total budget.

An attempted lookup emits one `pr_unit_lookup` JSON diagnostic with total and
per-operation elapsed milliseconds, flushed before any fresh-runner handoff.
Fixed phase names distinguish run/artifact/job
inventory, producer qualification, archive download and packet verification;
exceptional operations retain an `error` outcome. A phase's `success` means that
operation returned, not that reuse was admitted. The diagnostic contains no
provider paths, credentials, response bodies or exception text. It adds no
provider request or child process and does not change the lookup deadline,
required Actions outputs or packet format. The three actor-free controls in
`tools/promotion_unit_tests/test_ci_pr_unit_lookup_timings.py` exercise real
packet verification, provider failure and the unchanged expired-budget fresh
fallback, including visibility through a buffered output stream before that
fallback begins. Historical budget exhaustion without this diagnostic remains
unattributed; synthetic timing is not a live-provider performance claim.

An eligible prior run must have a successful exact-attempt unit job and fresh
upload, the matching context-derived artifact identity, immutable archive
bytes and the original canonical three-file packet. Every phase, source hash,
effect refusal and actual production call-coverage requirement still applies.
The aggregate records `executed` versus `reused` with the original run/attempt
and packet digest; a reused packet is not uploaded again as a fresh producer.
Producing-run/attempt artifact names avoid retry collisions. The aggregate
preserves GitHub's successful-unit-job retention on failed-job-only retries
of the same immutable run, without accepting future-attempt evidence.
Unknown or incompatible evidence retains fresh execution. The provider
inventory includes failures, pending runs and retry revisions in a complete
bounded qualification epoch. A later retry of a lower-ID run changes that
epoch rather than hiding behind ID ordering; incomplete history cannot reuse.
Reruns that invoke the helper always execute fresh units, and PR checkout
validation remains mandatory when toolchain binding is unavailable. The pure synthetic
tests in `tools/promotion_unit_tests/test_ci_pr_unit_reuse.py` exercise provider,
attempt, archive, coverage, dependency-byte and environment refusals without
network, Git or child actors. Real CLI/provider execution is complementary
integration evidence, not an admitted unit effect. This does not alter the
release packet's format or independent execution for every Main release.

The first runtime-regression cohort in
`tools/promotion_unit_tests/test_runtime_regressions.py` exercises actual
project-routing, mux-result, anchor-guard and parent/sub-agent turn decisions.
Its closed production imports and relevant production calls are admitted
explicitly in the same manifest; it is not a generic plugin-suite invocation.
Synthetic repository-state evidence does not create or access Git storage.
Real front-door, missing-socket, installed-hook, SDK-forwarding and JavaScript
delivery counterparts retain their existing periodic ownership. No Python
classifier assertion is treated as proof of a native or shell boundary.

`tools/promotion_unit_tests/test_peer_environment.py` re-exports the selected
actor-free functions from `libs/peer-launch/tests/test_peer_environment.py`. The original
module already loads the canonical flat `libs/peer-launch/peer_launch.py`;
the adapter does not preload production, rewrite imports or copy assertions.
Replacing only the original file prefix maps each unit to its packet identity.
All three files are hash-bound, and each unit must contribute actual
peer-boundary call coverage under the unchanged observer and budget.
The Windows launch units cover short DOS, long DOS/UNC and already-extended
executable selection, supplementary-character paths and unpaired surrogates
for dynamic and pinned calls without creating a process.
The separate explicit Dispatch `tests/native/test_peer_long_paths.py` uses the
existing real-venv peer fixtures for both routes. It requires actual Windows
execution beyond `MAX_PATH`, including paths below 260 Python code points that
exceed the UTF-16-unit limit, and checks exact argv, inherited streams and exit
status with both default and deliberately deep temporary names. The Unicode
boundary uses a distinct short fixture-owned leaf when the per-test name cannot
fit; an incompatible framework base is reported as unqualified rather than
mistaken for a launch failure. This is not part of the actor-free promotion packet.
The eleven separate packaging tests remain unqualified; this cohort does not
prove native peer launch, vendor synchronization or the complete library census.

`tools/promotion_unit_tests/test_bridge_contract_git.py` covers the source
guard's complete multi-batch object inventory and late malformed-header,
truncation and trailing-data refusals. Each native Git request retains its
ten-second deadline and local-only environment, with at most 256 queries rather
than an entire growing history. No provenance is dropped, and a later batch
failure cannot publish a partial object cache. These four actor-free controls
do not replace the real native full-history validation.

The shared lazy-dispatch cohort re-exports the three original classes from
`libs/lazy-cli-dispatch/tests/test_dispatch.py` through
`tools/promotion_unit_tests/test_lazy_dispatch.py`. Its fourteen class/method
suffixes map one-to-one to the original identities; no assertion body is copied
or moved. The adapter loads the canonical library source and original test
module directly, without its path-only conftest or an installed library.
All three files are hash-bound in the same manifest and every aliased case must
contribute actual library call coverage under the unchanged effect observer.
This bounded mapping does not establish the unfinished full-library census.

`tools/promotion_unit_tests/test_fleet_contracts.py` re-exports the exact
functions and parameterization from both original `libs/fleet-contracts/tests/`
modules. Replacing either original module's file prefix with the adapter path
maps each case to its release identity; their disjoint function names make the
mapping injective, and a duplicate name fails collection. The original tests,
canonical package initializer and both production modules remain hash-bound.
The path-only conftest is not executed and no assertion body, import, effect
rule or collection-root restriction is rewritten. Every admitted case must
contribute actual library call coverage under the same observer and budget.
This qualifies that bounded library cohort, not the whole historical census.

`tools/promotion_unit_tests/test_pr_target_probes.py` re-exports the nine
original in-process controls (now in `tools/promotion_unit_originals/`;
Worktrees keeps a shim). Their source, adapter and canonical import closure are hash-bound. Each case
must contribute actual `pr_publish` call coverage under the unchanged effect
observer and unit budget. The controls preserve fresh destination authority
and lock coverage while rejecting redundant target enumeration and nested
lock resolution. Git and bounded-process modules load native spawn helpers
only in their actual process callers, not when importing target policy.
Real-Git missing-remote, repoint and lock-count counterparts
in `test_pr_remote_evidence.py` remain outside the unit packet. This enrollment
does not establish native latency or complete Windows qualification.

Credential replay and native identity controls in Worktrees'
`test_update_auth.py` and `test_update_auth_probe.py` remain native tests,
outside that unit enrollment. Their isolated helper resolves the candidate's
explicit immutable module roots, not another editable checkout or site hooks.
The rendered Git helper retains `-I -S -B -X utf8`, the selected interpreter
and the five-second deadline. A timed-out owned child reports no successful status,
even if its recorded exit code is zero. Import-closure controls keep installer
cleanup and command-rendering dependencies out of the helper's startup path;
native process, routing and cleanup controls still qualify the actual behavior.
The cold policy-import control uses a 45-second child watchdog and a 60-second
item guard for native filesystem/import contention. This is a functional
import-boundary check, not latency qualification; authentication deadlines,
two-worker execution and the 240/900-second packet limits remain unchanged.
Registered-only find and strict-list first-touch calls use independent cases,
preserving each real CLI launch rather than accumulating two child deadlines
in one item. These calls and native strict-inventory ancestor controls use the
same 45-second child watchdog and 60-second item guard after native cold starts
exceeded twenty seconds. These functional allowances do not qualify startup
latency or change the original performance-packet limits.
The manual `Installation context full` workflow's `worktrees-git-probes`
portfolio runs the complete twelve-file Git/credential/observation packet on hosted Linux and
Windows at the exact dispatch SHA through the canonical contained runner.
It retains two actual workers, 240 seconds per group and 900 seconds including
preparation and cleanup. It is opt-in source qualification, not required PR CI,
installed rollout or completion of the broader publication-performance effort.

`tools/promotion_unit_tests/test_worktree_identity.py` re-exports the eight
original codec test functions and their unchanged parameterization from
`libs/worktree-identity/tests/test_worktree_identity.py`. Replacing only the
original module prefix maps its 72 cases injectively to release identities.
The original tests, canonical initializer and adapter are hash-bound; every
case must contribute actual codec call coverage under the unchanged observer,
root and budget. No original assertion body or production behavior is copied
or modified. This bounded mapping does not complete the historical unit census.

`tools/promotion_unit_tests/test_config_migrate.py` re-exports the original
config-migration functions and unchanged parameterization from
`libs/config-migrate/tests/test_config_migrate.py`. Replacing only the file
prefix maps all 38 original cases to their release identities. Its synthetic
temporary-file cases retain the actual atomic rewrite, backup, interruption
and idempotency assertions. The original tests and all four canonical
production modules are hash-bound, without executing their path-only conftest
or changing the observer, collection root or packet budget. Each case must
contribute real production call coverage. This is one bounded library mapping,
not complete historical-census or native-platform qualification.

`tools/promotion_unit_tests/test_dropin_registry.py` re-exports all nineteen
original functions from `libs/dropin-registry/tests/test_dropin_registry.py`.
Replacing only the original file prefix maps their identities to release nodes.
The original test and all four canonical package modules remain hash-bound;
every case must contribute actual production call coverage under the unchanged
observer, root and budget. Temporary-file, link and FIFO assertions execute on
the Linux release host without skips. The original platform availability rules
remain intact: a missing capability cannot become positive packet evidence.
This bounded mapping does not qualify the complete historical or Windows census.

`tools/promotion_unit_tests/test_plugin_resolve.py` re-exports the 29 original
local-resolution functions and their unchanged parameterization from
`libs/plugin-resolve/tests/test_plugin_resolve.py`, mapping 33 cases by replacing
only the file prefix. The original namespace-import regression starts a real
subprocess and remains outside this cohort, alongside the separate preparation
and execution suites. The original module and all five imported package modules
are hash-bound; every selected case must contribute actual production call
coverage under the unchanged observer, collection root and budget. No original
body or production behavior is copied or modified. Linux qualification includes
the original symlink-escape assertion. This is a bounded mapping, not a completed
historical or native-platform census.

`tools/promotion_unit_tests/test_docs_consistency.py` re-exports all 29 original
functions from `tools/test_check_docs_consistency.py`, replacing only the file
prefix for release identities. The original test and production guard remain
hash-bound; every case must reach an actual production call context under the
unchanged observer, root and budget. Paths, exact casing, headings, reference/
HTML links, file-versus-directory and real symlink-escape assertions execute
against synthetic temporary trees. No Markdown parser, count regex, original
test body or platform rule changes. This Linux mapping does not qualify the
whole historical census, native Windows or the separate metadata/Git portfolio.

`tools/promotion_unit_tests/test_activation_preservation.py` re-exports all
original functions and unchanged parameterization from
`libs/plugin-activation/tests/test_preservation.py`, mapping its 29 cases by
replacing only the file prefix. The adapter loads the canonical activation,
single-instance lease, drop-in registry and resolution packages directly,
without running path-only conftests. The exact imported source closure and
original test remain hash-bound; each case must contribute actual production
call coverage under the unchanged observer, root and budget. Synthetic original
snapshots, refused transactions, restoration, injected contention and real
symlink assertions execute on Linux without changing production or test bodies.
The same adapter additionally re-exports only the six explicit
`test_project_identity_memo_unit_*` functions from `test_plugin_activation.py`
(fifteen cases, including parameterization). They call the canonical registered-root resolver
with synthetic registry/input evidence and a substituted Git boundary, proving
zero Git probes for an unchanged memo, fresh work on a miss/input change, and no
positive publication for failed or uncertain probes. A synthetic source-file
fixture checks file/directory/ancestor A-to-B-to-A write-metadata invalidation and
legacy-origin refusal without creating Git storage or querying native ownership.
Native write-version change/refusal and handle cleanup use substituted API calls,
not the actual Windows kernel. The original source and
new import closure are hash-bound and the root resolver is a production coverage
target. Real Git, ownership queries, cross-process persistence and CLI composition
remain in the separately contained development portfolio; they are not admitted
unit effects. This qualifies no command/descendant process settlement, native
Windows or complete historical census.

The activation package's remote-identity compatibility export imports the
canonical pure-stdlib parser from `plugin_resolve.remote_identity`; both source
files are hash-bound in that existing import closure. This adds no unit nodes,
coverage targets, effects or budget, and does not enroll SSH dispatch tests.

`tools/promotion_unit_tests/test_remote_login_shell.py` re-exports five original
functions and their unchanged parameterization from
`libs/remote-login-shell/tests/test_remote_login_shell.py`. Replacing only the
file prefix maps thirteen callable cases to release identities. The original
test, canonical production module and adapter are hash-bound; each admitted
case must contribute actual production call coverage under the unchanged
observer, root and budget. No shell process is launched. The fourteenth original
case, `test_posix_login_shells_vocabulary`, asserts only a constant and has no
production call context. It remains an explicit unmapped policy residual, not
deleted coverage, a relaxed admission rule or a completed historical census.
