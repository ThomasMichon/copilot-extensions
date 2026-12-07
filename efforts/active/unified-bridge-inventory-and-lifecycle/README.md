# Unified Bridge Inventory and Lifecycle

## Goal

> Update agent-brige's vision, make an effort captureing this intent/spark, and get to work implementing.

**Root outcome:** implement the approved, project-scoped Bridge inventory and
lifecycle described in the [inception](inception-transcript.md), with one
conversation identity across hosting modes and a separate potential-target
surface. This outcome statement is the agent's reading of the request, not
additional authority.

**Latest operator completion directive:**

> fix and deploy agent-bridge to properly see and resolve all sessions, and ensure the work unifying CLI and ACP session representations is DONE.

The existing author retains this root and its work in progress. Reconcile
current source, existing pull requests and their owners before further changes;
do not launch a competing writer. Deliver relevant source fixes through normal
review, required CI, merge and Main release, then coordinate authorized Bridge
rollout with the retained installer and per-host owners. There is no blanket
service or agent restart authority.

**Root acceptance:** one supported inventory, representation and resolver finds
and deduplicates actual CLI and ACP native conversations by durable identity and
handle. Supported reads and safe contact preserve hosting mode and exact session,
with truthful native delivery and receipt states. Include interrupted and resumed
sessions and explicit unreachable-source coverage. Exercise the real consumer
path; schemas, service health and Host counts alone do not prove this outcome.
A completed stop/send child pull request does not complete this root.

**Latest operator consolidation amendment, verbatim:**

> I want "live-sessions" deprecated, in favor of a bridge simply having an "active" status, that can be filtered `agent-bridge list --active --fleet --json`

> It's a bug if agent-bridge lists a session is active simply because an extension process got left dangling

This is part of the same inventory and lifecycle root, not a competing effort.
An active bridge must correspond to the Copilot process currently serving that
native conversation. A surviving extension process alone does not establish
activity. Keep hosting mode, durable identity and lifecycle evidence distinct.
The common list must support active filtering and declared-fleet discovery;
unknown and unreachable sources cannot become false empty results. Preserve
configured exclusions and use each venue's owning provider, including CDEs,
rather than assuming every declared venue is a plain SSH alias.

The precise inactive-reason schema and compatibility representation are
implementation proposals to reconcile with the existing contract, not additional
operator wording. Deprecate the legacy listing through a supported transition
that preserves compatible callers. The already released hosting correction's
owner-coordinated adoption remains separate and can continue under its existing
authority while this consolidation clears normal source review and CI.

**Latest delivery priority, operator wording:**

> Makesuretheagentfixingbridgeisabletogetitsworkthroughanddeployed.

Drive the complete delivery outcome rather than remaining in passive observation.
Prove that normal Main promotion contains the merged source, then coordinate
rollout through each retained host owner and its gates, and prove a real CLI/ACP
consumer exchange. An owner-held prerequisite requires its proof or an explicit
bounded operator exception; source merge or healthy status does not lift it.
Preserve review, required CI, original queued messages and all other holds.

**Corrected operator rule:**

> "resuming worktrees routes to the previous session in that worktree". Creating a new worktree should create a new session within it.

**Current ordered assignment:** first reproduce and fix queued Bridge messages
that are not submitted when the target becomes idle, using a real sender and
target to distinguish idle detection from submission failure. Then continue the
unified inventory slice with fleet-wide discovery across the five selected
hosts, including remote registrations, managed ACP conversations and standalone
hosts, with host-qualified routes. This priority amendment preserves the root
outcome rather than replacing it with one intermediate fix.

**Approved prerequisite scope:** the operator selected `both` in the
prerequisite-source chooser recorded below: resolve the Dispatch native
validation failure and release materialization failure through normal source
gates. This extends the source assignment for those prerequisites; it does not
replace the root outcome or lift the retained runtime and ownership holds.

The operator separately approved diagnosing and fixing the complete-source
archive-publication prerequisite through normal source review, tests and
release gates, including a reviewed bounded archive-contract revision if
needed. Preserve complete source content, existing owners and all retained
holds. This does not authorize a competing repair, CI bypass or local rollout.

**Stored-stop sequencing amendment:** the operator selected `reader-first`:
ship the stored-stop readers before enabling stop writes, then use a reviewed
rollback-support transition. The new writer stays disabled during reader
expansion. This is source sequencing, not proof of installed reader adoption
or authority for installation, service changes or queue replay.

**Latest source-defect disposition:** the original Core owner's evidence path
is unblocked by an explicitly scoped manual relay, not by successful Bridge
delivery. Reconcile and correct the reported source defects: admitted steering
must reach an idle SDK session; exact message inspection must expose its bounded
original body rather than only receipt metadata; and a qualified live address
must resolve its intended native conversation. Distinguish current-source
defects from older installed-peer gaps before changing code. Preserve the
original messages, native identities, source owners and resource holds.

- **Kind:** completion
- **Now:** the original Core owner's diagnosis is unblocked by the coordinator's
  scoped relay of the original evidence and reply address. That relay is not a
  native Bridge consumption or acceptance pass. Reconcile the three reported
  source defects above against current source and deliver the required fixes
  through normal review, CI and release. The remote host's adoption stays with
  its retained maintainer, blocked by resident policy evaluation; no update by
  this author or installer-custody change is authorized.
  An earlier bounded read confirms its original
  conversation is idle and still awaiting evidence. The original evidence
  addendum remains admitted without SDK acceptance or consumption; earlier
  coordination messages also remain pending. The selected remote CLI is
  `0.9.503.dev1` and lacks the body-free pending-queue diagnostic. Its common
  remote inventory is unsupported. The coordinator receives one original-key
  blocker report for owner-led receiving and adoption reconciliation. No prompt
  replay, queue preparation, source takeover or runtime repair follows.
  The current local service has also undergone a native watchdog replacement;
  its health-probe failure cause and sustained continuity remain unqualified.
  Current passive metadata reports reader version one and no writer declaration,
  not fresh proof of writer activation or of its disabled state.
  The earlier client-correction adoption remains valid at its recorded instant:
  the retained installer confirms adoption of the released
  cursor-neutral read correction as selected and serving Bridge `0.9.607-dev2`.
  The installed streaming CLI matches reviewed development and Main. A real
  installed CLI read of an existing consumed receipt passes in 6.187 seconds,
  with empty stderr, no caller override and the same native conversation.
  This closes the client-correction rollout, not the failed native start,
  managed response, dedicated CLI, lifecycle, fleet or root acceptance.
  The original failed-validation journal, allocation, evidence and protected
  consumers remain preserved. A later coordination return confirms the original
  Core session is restored live with the same owner. Resume Bridge acceptance
  in coordination with that owner, who has the native-initialize failure as its
  next Core slice. The original key and journal remain untouched; no replay,
  further cleanup, competing writer, takeover or new validation run follows
  from this restoration. Exact native coordination is admitted to that owner
  and the retained resource creator. The coordinator relays Core's acceptance,
  and the creator's original message receipt confirms model-facing consumption.
  Common-selector coordination separately refuses with incomplete inventory
  while host-local exact registration confirms both conversations. A selected
  remote read attributes that unavailable source to `unsupported_operation`;
  it is not evidence that the restored owner is absent. Later local cache-only
  version-two and version-three reads join both native identities, but do not
  qualify the earlier cold-cache refusal. Preserve both consumer boundaries
  without repairing Core or changing a held remote runtime here.
  The original component update
  and status request are settled and must not be repeated.
  Normal
  promotion `46676542778` succeeds. Main #15201 merges as `ab62aef26f97`,
  Bridge `0.9.607-dev2`, pinning reviewed development `e75b3c0e6233`.
  Both released content paths and the complete 11,525-node, 607-target template
  match; the 300-second budget and disabled production stop writer remain.
  Source release alone is not installed adoption or full root acceptance.
  The separate installed result above closes only this client rollout.
  Before restoration, no admitted Core owner or accepted successor was
  established; recovery and custody required the operator's decision.
  The original-owner return above supersedes that absence, not the resource
  preservation requirements. Preserve the original
  failed-validation key, journal and evidence without replay, cleanup, competing
  writer or assumed takeover. Independent client delivery does not lift that
  hold. Source #15200 merges as `e75b3c0e6233` after exact-head
  approval, required CI, whole-file strict checks on both targets and both native
  jobs. All six authored blobs and both trailers match. All 11,525 admitted units
  pass in 151.299 seconds under the unchanged 300-second budget. Source merge is
  not release, installed adoption or full root acceptance.
  The intended normal keyed creation reaches a native-start timeout with its
  original journal still pending and no returned native identity or first turn.
  The added idle-only cleanup condition refuses, but the normal supported
  non-force end then succeeds under the existing cleanup class. Its managed row
  is absent; the original pending journal, workspace and unconfirmed native
  history remain with their creator. This is not physical reclamation or
  permission to replay the creation.
  Preserve the original allocation, evidence, deadline and creator custody;
  neither an intermediate native registration nor a timeout authorizes replay.
  The read correction removes an unnecessary cursor-owner lookup, not the
  native-start failure. Its focused controls and real source-CLI receipt read
  pass; broader backend receipt-test discrepancies and actual native-start
  diagnosis remain separate root gates. The native Bridge-only
  update completes with exit zero. The selected and serving `0.9.607-dev1`
  runtime contains all six reviewed changed modules. Fresh protected-consumer,
  configuration, old-message and unrelated-selection checks pass; earlier
  discrepancies remain separate. This proves adoption, not common-consumer or
  root acceptance. The creator retains the earlier workspace and claim.
  Selected native code treats plain self-session claims as advisory for its
  ordinary obligation gate, while protected producer, pair and handoff gates
  remain blocking. Classify the actual claim and native admission predicate;
  neither its active label alone nor an unconfirmed null observation proves
  capacity or settlement. Preserve actual gates, cleanup custody and the
  original validation limits. Normal promotion
  `46640989961` succeeds. Main #15199 merges as `8368cd7fec58`, Bridge
  `0.9.607-dev1`, pinning reviewed development `e26694ca05b9`. All twelve released
  content paths and the complete 11,521-node, 605-target admission match.
  The 300-second budget and disabled production stop writer remain intact.
  This proves source release, not installed adoption or root completion.
  Source #15198 merges as `e26694ca05b9` after
  current-head Copilot approval, resolved feedback, required CI and both native
  OS jobs. All sixteen authored blobs and both trailers match the merge.
  All 11,521 admitted units pass in 145.420 seconds under the unchanged
  300-second budget. Preserve the earlier failing consumer and original cleanup
  custody. The creator's fresh workspace observation is pending, not confirmed
  finalization or permission to replay cleanup. Retained-owner adoption of the
  earlier active/fleet release passes. A new disposable ACP conversation
  resolves by managed ID, native ID and workspace handle to one common row.
  New keyed echoes complete before and after a confirmed same-native resume.
  The common bounded read still refuses the completed result because its native
  content origin is unconfirmed. Preserve that failing consumer, ordinary
  durable-queue semantics and independent native-transport enrollment; do not
  relabel older history or manufacture native acceptance from queue admission.
  The dedicated CLI lane, complete lifecycle and fleet acceptance remain open.
  The existing runtime owner ends and later confirms conclusion of the new
  native conversation. Its workspace and session-resource claim remain active
  after normal finalization and tracking-writer failures. That creator retains
  cleanup custody; do not replay uncertain operations or allocate another lane
  to avoid the unresolved disposition.
  Normal promotion
  `46602707764` succeeds and Main #15196 merges as `854a591346ae`, Bridge
  `0.9.605-dev1`, pinning the reviewed #15183 development source
  `3b3604a8b13b`. All 21 released content paths match. The complete
  11,507-node admission, 604 targets, source bindings, 300-second budget and
  disabled production stop writer remain intact. This is source release,
  not installed adoption or root completion. Preserve all exclusions, consumer identity
  and existing scope limits. Complete the remaining lifecycle and root gates,
  not only this listing slice. The
  [implementation journal](journal/2026/11.30-acp-hosting-and-admission.md#active-fleet-consolidation-amendment)
  retains the qualification history. No installed activity migration or root
  completion is claimed. The released
  hosting correction's retained-owner adoption and dedicated consumer return
  continue independently under their existing limits. The passive
  potential-placement API, client and command merge in
  #15060 as `1aec8de5cb0c` after current-head approval, resolved threads,
  required source CI and both native OS jobs. All 23 authored blobs match
  the confirmed merge. Normal Main promotion `46332762222` succeeds and
  releases Bridge `0.9.593-dev1` at `0c4713e773ba`. All 19 released content
  files match, the admitted Dev template and complete admission order remain
  intact, and the production stop writer remains disabled. The retained target
  installer reconciles its existing bounded approval and completes the native
  update, with selected/installed source and protected-consumer preservation
  verified. The real scoped consumer still fails. A concurrent health and native
  stack control attributes one failure to a synchronous standalone Host registry
  read on Bridge's event loop. The bounded, shared off-loop correction merges
  in #15092 as `cd58a1d49e5b` after current-head approval, required source CI,
  both native OS jobs and zero unresolved threads. All ten authored blobs and
  both commit trailers match the merge. Normal successor promotion
  `46357601868` succeeds and Main #15098 merges as `7bd23e26ae8f`, Bridge
  `0.9.595-dev1`. Its admitted Dev `fd26b95b6bee` contains the correction.
  All six released content paths match; the logical admission template,
  11,415-node order, 594 coverage targets, source bindings, 300-second budget
  and disabled stop writer remain intact. The retained installer then completes
  component adoption with exit 0 and confirms selected/serving identity,
  exact installed source and protected-consumer preservation. Its first scoped
  consumer still returns incomplete inventory. A later source snapshot joins
  both original CLI conversations to their workspace scope; native-ID and
  handle inspection and a bounded read pass. A new keyed common-selector
  request reaches a new model turn in the unchanged native conversation.
  Its original receipt reaches consumption, and a correlated qualified reply
  reaches the initiating model. Global discovery stays incomplete. This does
  not erase the earlier cold-cache failure, prove a busy-to-idle transition,
  supply actual ACP evidence or complete the root. Local managed-session
  discovery returns an empty list; another observed host has no eligible
  existing ACP candidate. Other hosts and complete acceptance stay under
  their owners' gates. See the
  [registry-read delivery record](journal/2026/11.30-registry-read-stall.md).
  Dedicated ACP validation then reaches native idle but fails its required
  ten-second registration. No first turn is confirmed. Deadline cleanup ends
  the new native and finalizes its workspace, with physical storage retained
  under its producer-disposition guard. Its original journal is not replayed.
  The resulting retained-ACP hosting correction merges in #15135 as
  `0a7fd2b0dfb2` after current-head approval, resolved feedback, all required CI
  and both native OS jobs. All 11,494 admitted units and strict whole-file
  checks for the four changed Python files pass. All ten authored blobs and
  both commit trailers match the merge. Normal promotion `46531083518` succeeds
  and Main #15151 merges as `1e2df1df5678`, Bridge `0.9.602-dev1`, pinning
  Dev `a32cf8d20f95`. All six released authored content paths match. The
  admitted template, all 11,494 nodes and 601 coverage targets in order,
  source bindings, 300-second budget and disabled production writer remain
  intact. Retained-owner adoption and the real ACP consumer remain next; see the
  [ACP hosting record](journal/2026/11.30-acp-hosting-and-admission.md).
  A separate native consumer also reports `Bootstrap host retirement is unconfirmed`
  at runtime admission. Preserve that blocker and its original Host through the
  retained runtime owner; the registry-read correction does not clear it or
  authorize cleanup.
  The represented consumer now supports a real scoped native-identity lookup
  and bounded read. A new local existing-conversation probe reaches original
  keyed admission, SDK acceptance and model-facing consumption; a reply
  confirms a fresh turn in that same native conversation. Selected remote
  hosts retain explicit unavailable-source evidence, not empty rosters.
  Existing mixed `targets` and creation semantics remain unchanged. Cached
  assignment stays separate from current admission. The next steps are
  owner-gate reconciliation, coordinated adoption and the remaining fleet, lifecycle
  and complete-flow gates. This does not close the root or earlier receiving.
  The scoped and explicit-host inventory slice merged in #14034.
  The Phase 3 shared exact selector and read-only `show` consumer merged in
  #14206; its source release is verified. Explicit local read/wait adoption
  of exact identity and bounded result observations merged in #14227 after
  approval and exact-source CI; all 22 changed Bridge paths are verified in
  the normal `0.9.533-dev1` Main promotion. This is not installed adoption.
  The opt-in exact local ordinary-send consumer merged in #14273 after
  approval, exact-head strict CI and Linux/Windows native qualification.
  All nine changed runtime files match Main `60abcf8e8e7c`, Bridge
  `0.9.537-dev1`; this is source-release evidence, not installed adoption.
  The remote native-result provider foundation and its approved Dispatch
  empty-outbox contention prerequisite merged in #14329 after fresh required
  CI, whole-file strict checks and Linux/Windows native acceptance.
  All 14 non-changefile paths match Main `5fac4d477175`, Bridge
  `0.9.540-dev1`, after normal promotion #14363. The authenticated remote HTTP
  result adapter and explicit client method merged in #14365 after a fresh
  approval, exact-source CI and Linux/Windows native qualification. All 12
  non-changefile paths match Main `a2c673b4b3ed`, Bridge `0.9.542-dev1`,
  after normal promotion. Explicit-host CLI read/wait adoption merged in
  #14370 after a clean approval, required CI and both native jobs. All ten
  non-changefile paths match Main `6cf7f63dadf6`, Bridge `0.9.543-dev1`,
  after normal promotion. The carrier-only exact native prompt provider
  merged in #14380 after exact-head approval, required CI and both native
  jobs. All 16 non-changefile paths match Main `88fc5bc7eca1`, Bridge
  `0.9.546-dev1`, after normal promotion. The additive HTTP native-prompt
  adapter and explicit client method merged in #14397 after fresh approval,
  required strict CI and both native jobs. All 15 non-changefile paths match Main
  `5cb8a030cf283f0249c8b0b783c471e6bb61def0`, Bridge
  `0.9.550-dev1`, after normal promotion `45414806842`.
  The opt-in explicit-host managed send consumer merged in #14404 after
  fresh approval, required CI and native qualification of its unchanged
  runtime/test bytes on both operating systems. Normal source release is now
  verified in Main `b05bf87c6cd7e7ddcb717dd77f2face730031f39`,
  Bridge `0.9.556-dev1`, after successful promotion `45562142976` (#14506).
  Earlier TTY and archive failures remain historical evidence, not proof of
  their root causes being resolved by this effort. Existing #12680 retains
  its TTY diagnostic investigation.
  The independent exact registered-inbox carrier provider merged in #14419
  after exact-head approval, required strict CI and both native OS jobs.
  Its runtime and tests match that same normal Main release. The additive HTTP
  adapter and explicit client method merged in #14524 after current-head review,
  required strict CI and Linux/Windows native qualification. All 83 local
  contained carrier/API and retry/cutover controls and 94 actor-free inventory
  units pass. Normal promotion `45598981628` succeeds after the independently
  owned #14538 candidate-source correction. The adapter's released runtime,
  docs, tests and native workflow match Main `859ea59968e2`, Bridge
  `0.9.558-dev1`. All 94 inventory nodes, 70 selected source hashes and 44
  coverage targets remain admitted. The opt-in explicit-host registered-inbox
  CLI consumer merged in #14549 after exact-head approval, strict source CI
  and both native OS jobs. All 164 contained parser/client/carrier controls
  and 102 actor-free units pass. It preserves exact host/session/sender/key
  binding and reports admission only. Its eight released content paths match
  Main `138d0ac9dbc43f05ed843c372c6053052290d195`, Bridge `0.9.561-dev1`,
  after normal promotion `45625102510` (#14564). All 102 inventory nodes,
  70 development-source manifest entries and 44 Bridge coverage targets remain
  admitted under the unchanged profile and 300-second budget.
  The ordinary send/read/wait default slice merges in #14572 as
  `aa075be82f91a08a33b28cf85bb568f25c5652c8` after clean hosted and local
  review, resolved threads, canonical source CI and both native OS jobs.
  Normal Main release initially fails installed-Manager TTY qualification
  in run `45751230461`: the rendered consumer exits `4294967295` before
  its keyboard-driven quit dialog. Watchdog #14688 records this occurrence;
  the existing #12203/#12680 investigation retains diagnosis and ownership.
  This is not a root-cause finding or accepted-flake exception.
  The externally started successor `45752176044` succeeds. All 31 runtime,
  test, workflow and public-document files match normal Main
  `c230cde9b46f1ab704e2aa52c28577175a680bb4`, Bridge `0.9.569-dev1`,
  after #14691. Its logical admission retains all 119 Bridge controls in
  their original order, every original unit node and the 300-second budget.
  The released manifest uses the existing release projection; effort files
  remain Dev-only under the independently owned release-scope policy.
  This verifies source release, not diagnosis of the earlier TTY fault.
  Lifecycle migration remains open. The identity-pinned provider slice adds
  identity-pinned workspace resume through the existing native, retained and
  singleton owners. Its separate capability and exact route prevent a selected
  conversation from becoming a newer head during lookup-to-resume.
  Its 58 exact/retained controls, 178 legacy native controls and 142 actor-free
  controls pass locally. A retained-successor correction passes 30 focused
  controls. All 11 changed Python files pass whole-file strict checks for Linux
  and Windows targets; install, documentation and module-size guards pass.
  #14705 merges on November 26 at 06:24:09 UTC as
  `f9243b29211aa8418fe3bec1ad78ba63a3909ba7` after current-head approval,
  no open threads, required source checks and both native OS jobs.
  All 17 published blobs match the confirmed merge. Natural Dev CI
  `45767942749` and normal promotion `45769032231` pass. All 13 released
  content files match Main `e0a62de772b705be095b9547c32dfc99b01f0ee9`,
  Bridge `0.9.573-dev1`, after #14713. The logical release admission keeps
  all 10,615 original nodes in order, 142 Bridge controls, the new helper's
  coverage and the 300-second budget. The provider is source-released.
  No CLI lifecycle migration or installed adoption is claimed.
  No competing release repair, qualification bypass or installed adoption is claimed.
  The original
  application materializer correction is verified in Main from #14339;
  its independently owned #14349 follow-up and regression match that same
  Main snapshot. Full-effort release closure remains open; no competing
  materializer implementation was added.
  The carrier and HTTP expansions did not themselves migrate ordinary CLI
  callers. Their later ordinary default migration is now released; specialized
  delivery, history and receipt operations retain their existing owners.
  The released default slice qualifies plain send/read/wait defaults over the
  released exact selector, with an explicit legacy escape and unchanged
  specialized delivery/history/receipt operations. The root project guard and
  Dispatch continuation/startup/observation producers preserve their intended
  owners across project boundaries. Profile and implicit-startup examples use
  explicit legacy selection. Qualified peer replies retain their existing
  host owner; worktree startup pins the session ID returned by JSON resume.
  The current source passes 119 actor-free controls, 55 focused Bridge
  parser/peer controls and the final 83-case Dispatch rerun. The preceding
  201-case Bridge and 117-case Dispatch packets retain qualification for
  unchanged neighboring behavior. Whole-file strict checks pass all seven
  files in the latest delta on both target platforms through the repository's
  selected-file checker; the canonical local inventory stalled before checking.
  Unchanged files retain their earlier whole-file qualification.
  Install-contract, documentation, module-size and whitespace checks pass.
  Worktrees' generated related-repository dispatch and exploration examples
  now select legacy startup explicitly. All 39 selected resolver/acquisition
  controls pass under the unchanged limits, including five complete-command
  cases. Both complete touched Worktrees files pass strict checking for Linux
  and Windows. The cold preparation attempt exceeded its aggregate budget;
  verified prepared-environment reuse passes and does not erase that limit.
  The latest correction qualifies the real root parser's legacy caller reuse,
  complete hint argument order and specialized receipt-wait owner: all 13
  selected controls pass and run in both existing normal native OS jobs.
  The generated guard and CodeSpace-map startup hints now agree with the
  related-repository planner. The current contained rerun passes 39 resolver,
  128 guard and 18 CodeSpace emitter cases under the unchanged limits.
  Local whole-file checking of the seven-file delta stopped during ordinary
  consumer materialization before MyPy started; it supplies no type verdict.
  The first current canonical CI run then finds two typing errors in the
  complete CodeSpace emitter: an implicit exception re-export and an empty
  list. The correction imports the same exception from its defining owner
  and annotates the existing list. Both complete CodeSpace files now pass
  strict Linux/Windows checks; all 18 emitter cases pass unchanged.
  Final exact-head canonical source CI supplies the passing verdict after
  that typing correction.
  The existing owner's reader #14658 and separate data migration #14662 now
  remove the storage prerequisite without a competing implementation.
  The pinned target integration uses that delivered v3 encoder and preserves
  all 10,375 target nodes, all 119 Bridge controls, source/target order and
  the 300-second budget. The 698,230-byte manifest meets the unchanged
  1 MiB cap. Strict type/order roundtrip, all 72 selected input bindings,
  a fresh actual receipt-file consumer and all 119 focused unit controls pass.
  The only change among the other 38 owned paths is an upstream Dispatch
  README addition; the remaining 37 retain their qualified bytes.
  A later catalog-only rebase preserves all 10,382 nodes from target
  `3c9f2140dc39`, yielding 10,399 nodes and 698,471 stored bytes with the same
  119 Bridge controls, bindings, targets and budget. All 38 other owned paths
  retain their published bytes before this status update.
  Final head `ece0d66c208e` preserves all 10,431 target nodes and yields
  10,448 admitted nodes, 1,504 bindings and 549 targets under the same budget.
  All 38 other authored files are byte-identical to the clean-reviewed code.
  The actual required checks and both native jobs pass before normal
  role-scoped self-merge. All 39 published blobs match the confirmed squash
  merge. That default slice is released as recorded above; effectful lifecycle
  selectors, potential targets and the full root remain separate.
  This sequencing is the author's next implementation slice, not
  additional operator scope.
  Queued-delivery attribution remains separately open at the installed-adoption
  boundary: the real notification reached the owned model, but its original
  receipt lacked consumption. Relevant fixes #13862 and #13883 are released;
  that does not prove adoption or resolve every queued-input stall.
  The opt-in workspace resume caller merges in #14719 on November 26 at
  09:43:01 UTC as `9fa4d16c97276e28d4a726adaa2467cc7e37a2ca`.
  Current-head Copilot approval, resolved threads, both exact-source CI runs
  and both native OS jobs pass before normal role-scoped self-merge.
  All 14 published blobs match the confirmed squash merge. Local qualification
  passes 246 actor-free controls, the actual focused source-effect guard,
  65 contained parser/client/HTTP/native-owner controls and whole-file strict
  checks on Linux and Windows. The final manifest retains all 11,134 target
  nodes in order and adds 37 caller controls under the unchanged budget.
  All ten released content files now match Main
  `ddf9a6ee068155972976ee3f99da1a2a66c9c9a8`, Bridge `0.9.575-dev1`.
  The logical release packet retains all 11,171 published nodes in order,
  valid owned source bindings and the 300-second budget. The opt-in caller
  is source-released. Stop/end selectors, default lifecycle migration,
  full-flow qualification and installed adoption are not complete.
  Ordinary resume defaults merge in #14739 on November 26 at 13:02:42 UTC as
  `559d355878703d9290e5db28df54902bc9c4d307`, after current-head approval,
  resolved threads, required source CI and both native OS jobs. All 13
  published files match the confirmed squash merge. The caller uses the
  common selector in both hosting modes and refuses a changed head.
  Existing strict and hosting-fenced forms keep their original selectors
  without a Dispatch update or new child environment. This preserves running,
  older and rolled-back producers while unqualified ordinary resume uses the
  common selector. Explicit exact selection retains compatible fences, and
  generated singleton-profile recovery hints select legacy matching.
  All 267 focused source-effect controls pass without forbidden effects.
  The five Python files in the reduced final diff pass whole-file strict
  checks for Linux and Windows. The final manifest retains all 11,183 target
  nodes in order and adds 21 controls under the unchanged budget. Normal
  source release is verified in Main
  `c13efa6353e358323d27e6becaf70fd9c9e6b810`, Bridge `0.9.578-dev1`,
  after successful promotion `45826076819`. All nine released content files
  match, with the complete 11,204-node census, order, owned source bindings
  and 300-second budget preserved. No installed adoption is claimed.
  Reader-first stored-stop support merges in #14767 as
  `7684e5b1d789542e0a5ba5b0046a83d5bf7d36eb` after exact-head approval,
  resolved threads, required source CI and both native OS jobs. All 25
  published blobs match the confirmed merge; both commit trailers also survive.
  Production exact-stop writes remain disabled. Natural Dev CI
  `46237087560` and normal promotion `46237725105` pass. All 20 released
  content paths match Main `d2040f8cfee801f9e061eac463a120676a49d77f`,
  Bridge `0.9.588-dev1`, after #15006. The projected admission keeps all
  11,269 nodes in order, 196 Bridge controls and the 300-second budget.
  One retained installer owner now reports canonical reader adoption with
  protected consumers and unrelated selections preserved. Older-reader
  retirement remains unconfirmed, so writer activation stays closed.
  A real project-scoped exact lookup still returns incomplete inventory while
  all-project lookup finds the same native CLI without project/worktree/machine
  metadata. The passive-owner counterexample now has a source correction and
  contained HTTP qualification. Compatible stale identity rows can seed a cold
  cache without refresh credit, and an exact owner native ID joins an
  unqualified registration. Consecutive degraded reads can update retained
  identities until a good snapshot exists. The correction merges in #15016 as
  `8f49358603e25d55363222d99c7f6f62a11ab56c` after current-head approval,
  resolved threads, required source CI and both native jobs. All 15 published
  blobs and both trailers match the merge. Exact-source CI qualifies all eight
  changed Python files on Linux and Windows; local strict checking had stopped
  before MyPy. Natural Dev CI `46252305272` and normal promotion `46252813829`
  pass. All ten released content files match Main
  `09f3279e33902e3d460ab62c2002b090ae7b37c3`, Bridge `0.9.590-dev1`,
  after #15022. The logical admission retains all 11,280 nodes in order,
  576 coverage targets and the 300-second budget. Production stop writes remain
  disabled. The retained installer reports successful component-scoped adoption
  with all preservation gates passing. Independent observation confirms serving
  `0.9.590-dev1`, but the original scoped lookup still returns 503; all-project
  lookup finds the same native CLI without workspace scope. Exposed project
  sources still reject stale rows, unlike inventory-only sources. The expanded
  exposed-source regression now fails at the same selection boundary before
  correction. The two-line caller correction passes all 80 inventory,
  source-evidence and metadata cases without granting stale liveness, control
  or current-refresh credit. Normal review, required source CI, both native
  jobs, Main release and owner-coordinated real consumer validation remain
  open. The first candidate receives exact-head approval and passing required
  source CI; all Bridge packets pass on both native platforms. The wider
  Windows job exposes separate Dispatch setup and 49-request fixture timeouts.
  Focused controls pass. The operator-approved budget amendment now permits
  scoped per-test corrections under unchanged aggregate caps, with separate
  fixture preparation measurements. The revised functional source passes both
  native platform jobs. A redundant testing-guide summary exceeded its file cap
  and is removed without changing the qualified runtime, tests or workflow.
  Final head `5e5d591d551b` receives fresh Copilot approval with no open
  findings, passing required source CI and passing native jobs on both
  platforms. Source #15031 merges on November 29 at 14:03:52 UTC as
  `47ed44ab1a01d0e57e15bd3e41e68f71bb09df05`. All ten published blobs and
  both commit trailers match the merge. The root tracker stays open and the
  retained source worktree advances cleanly onto that merged Dev commit.
  Natural Dev CI `46270757452` and normal promotion `46271359535` pass.
  Main #15039 merges at 14:38:12 UTC as
  `01d0061c2724f9df5ee4c2f2edaccee22a8590c7`, Bridge `0.9.591-dev2`.
  All six released content paths match; all 11,287 logical nodes, 577 coverage
  targets, 1,571 verified Dev bindings and the 300-second unit budget remain
  admitted. Stored-stop writes remain disabled. This proves source release,
  not installed adoption. The retained installer then reports successful
  Bridge-only adoption and preservation checks. Independent native-ID and
  worktree-handle lookups for both retained CLI conversations pass on actual
  serving `0.9.591.dev2`, preserving their identities, scope, Mux hosting and
  registered control. Global coverage remains incomplete and receives no
  freshness credit. The legacy resolver still returns no identity for the same
  handle, and scoped observation rejects missing stored scope. Next: align
  those real consumers and automatic peer return with the canonical owner
  identity without weakening guards or requiring producer repair.
  The new shared represented-scope adapter now has contained counterexamples
  for lookup, scoped observation and automatic return. It reuses the canonical
  projection without registration writes or refresh. Local qualification passes
  20 new HTTP and 75 existing observer controls plus 159 actor-free units and
  whole-file strict checks for Linux and Windows targets. Review, required CI,
  normal release and retained-owner adoption remain open; see the
  [consumer correction journal](journal/2026/11.29-passive-scoped-inventory.md#shared-represented-owner-scope-consumer-correction).
  Continue the root rather than declare the merged slice complete.
  The represented-scope review correction now retains the selected connected
  identity component, normalizes local machine case before grouping and removes
  unrelated per-managed-session database serialization. All 31 HTTP controls,
  163 actor-free controls and nine complete Python files pass local functional
  or Linux/Windows strict checks as applicable. The related Dispatch idle
  verification-lock counterexample is reproduced and corrected; its nine
  contention/lease controls and 11 selected native telemetry cases pass under
  unchanged aggregate limits. Fresh source review, CI, release and installed
  consumer acceptance remain open.
  Both native platform jobs pass for that revision. The next hosted review
  identifies a qualified-address fallback around known owner scope. Four HTTP
  counterexamples fail before correction; all 37 represented-scope controls
  pass afterward, including registration-only compatibility without a cached
  owner. Follow-up local review finds no significant issue. Fresh exact-source
  gates and installed acceptance still apply.
  Source #15048 merges on November 29 at 19:15:03 UTC as
  `96548e23ebb71d7c7a2e0daaf753968d8513ae7e` after current-head Copilot approval,
  both required CI runs and both native platform jobs pass. Both threads are
  resolved. All 18 published blobs and both trailers match the merge. Normal
  Main release, retained-owner adoption and the real resolver, observer and
  qualified-return evidence remain open.
  Natural Dev CI passes. Promotion `46300564522` passes source units, Windows
  Resume, installed Manager TTY and artifact attestation, then fails initializing
  the pinned signer's Public Good verifier after its existing retry. #15056
  records this occurrence; #12078 retains the unresolved cause. No release,
  accepted flake, failed-workflow replay or local adoption is claimed.
  Preserve the separate registration/Driver owners and continue the remaining
  root plan and owner-coordinated rollout.
- **Return:** finish the remaining selector, guarded lifecycle, qualification
  and release gates below, then return the driving worktree to its retained
  earlier objectives. Do not equate this source slice with receiving recovery.

**Acceptance:** every applicable Plan and Validation Plan item is resolved or
explicitly transferred to a named tracked objective; source changes are reviewed,
merged and verified in the normal release; the public docs and guidance describe
the new contract. The latest directive also requires owner-coordinated Bridge
rollout and the real inventory, resolution, read and safe-contact evidence above.
Do not treat source release as installed adoption.

- **Slug:** `unified-bridge-inventory-and-lifecycle`
- **Repo:** copilot-extensions
- **Branch(es):** the existing managed source worktree, with serial dependency-ordered PR slices
- **Created:** 2026-11-21
- **Status:** Active
- **Vision:** [Bridge inventory](../../../visions/plugins/agent-bridge/README.md#listing-defaults-to-registered-excludes-archived), [potential targets](../../../visions/plugins/agent-bridge/README.md#potential-target-discovery), [creation](../../../visions/plugins/agent-bridge/README.md#deliberate-creation-prefer-owned)
- **Umbrella issue:** #13811

## Guiding Intent

Make Bridge a legible conversation layer rather than a choice among
managed-session, interactive-registration and workspace catalogs. Discoverable
does not mean currently controllable. Preserve independent evidence for
assignment, process liveness, source completeness and delivery.

Reuse Worktrees' workspace/head/assignment facts, Driver hosting and Bridge's
existing registration, target, lifecycle and namespace owners. Do not construct
another authoritative registry or make listing trigger execution.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Normalization author | Owns reviewed intent, implementation, qualification and source PRs | #13811 and its managed source branches |
| Registration recovery author | Provided the merged registration and passive-catalog prerequisite | #13797 |
| Existing workspace, Driver and venue owners | Retain their allocation, hosting, policy and resource boundaries | Their existing source contracts and linked efforts |

## Coordination

- **Topology:** serial PRs in dependency order; retain the existing worktree's
  ownership and pull it forward after each merge.
- **Host (owns PRs):** Normalization author.
- **Delegates:** none assigned by this plan.
- **Handoff:** retain this canonical effort, exact current slice, review state
  and original limits; a source PR does not transfer deployment custody.
- Reuse merged #13797 rather than opening a replacement. Its registration
  and passive local catalog owners retain their boundaries; resolve actual
  content overlap through the original author.
- Preserve the separate freshness work in #11298 and namespace latency work in
  #5761. Unavailable observations do not authorize repairing their services.

## Context

Existing Bridge sources already compose managed sessions, the Host index,
interactive registrations and workspace discovery in a typed target inventory.
The public command surface still exposes different categories and selection
rules. A process can remain alive while its receiving extension fails and its
workspace discovery source is incomplete. A zero in one index is therefore not
a machine-wide process count or proof that no bridge exists.

The change extends the [Bridge vision](../../../visions/plugins/agent-bridge/README.md).
It follows [service-contract evolution](../../../docs/patterns/service-contract-evolution.md)
and the existing [session-hosting boundary](../../../visions/session-hosting/README.md).
The implementation must expand receiving owners before migrating consumers,
preserve supported legacy callers and rollback, and retire duplicate public
terminology through a declared transition rather than change an old JSON shape
silently.

## Request

The [public-safe inception](inception-transcript.md) retains the original
request, the explicit new/resume correction and the instruction to reconcile
the driving worktree's charter. Its one example project name is generalized.
The current contract is the approved proposal with that correction applied.
The later consolidation amendment and its active-process correctness rule are
preserved verbatim in Goal. They extend this same root to the common
`list --active --fleet --json` surface and deprecation of the separate listing;
they do not authorize a new competing implementation or unrelated runtime repair.

## Scope Approvals

The operator explicitly approved the proposed normalization and assigned vision,
effort capture and implementation. Normal relevant source tests, source PRs,
understood rebases and required review/CI are included.

The initial source assignment did not authorize live installation, daemon replacement,
extension reload, receiver enrollment, queue replay, credential/access changes,
conversation replacement, unrelated source repair or fleet rollout. Preserve
existing installer, registration, receiving and resource owners. A reviewed
plan, a released package or a process observation is not new effect authority.
The later completion directive below extends this to owner-coordinated Bridge
rollout, without transferring those owners' custody.

The later ordered assignment permits a bounded real sender/target reproduction
of queued delivery. It does not authorize replay of previously uncertain
messages, receiver enrollment, conversation replacement or deployment.
Copilot Driver core code remains with its existing owner and must not be edited
by this effort. Keep test packets bounded on a busy host. The initial fleet
scope used a configured five-host selection, not committed personal machine
names. The later consolidation amendment uses the declared fleet and its venue
owners while preserving configured exclusions, current custody and independent
rollout authority.

For the initial inventory slice only, the operator approved one local
backup-preserving history normalization before publication: soft-reset to the
branch's merge base, then make one commit with an identical tree, public commit
identity and both required attribution trailers. This avoids an installed
publisher's title-only multi-commit squash. It permits no hard reset, other
branch rewrite, runtime change or gate bypass. The normal managed PR flow
continues afterward; this is not standing rewrite authority.

For the selector/inspection PR only, the operator separately approved a backup,
soft-reset of unpublished local commits to their merge base, and an identical-tree
recommit with the no-reply identity and both attribution trailers before normal
publication. This excludes hard reset, shared-history rewrite, source discard,
runtime changes and review/CI bypass. It is not approval for later serial PRs.
The driving owner retains the exact question and affirmative response.

For the remote-result provider PR only, the operator approved this separate
question, verbatim:

> The next Bridge PR includes the retained merge journal and the new remote-result provider. The installed publisher's multi-commit squash drops the required commit trailers.
>
> May I make one local history normalization in the existing source worktree: preserve a backup branch, soft-reset only its unpublished commits to their merge base, and create one commit with an identical tree, the public commit identity and both required trailers? Normal PR review and CI still apply. This excludes hard reset, shared-history rewrite, source discard and runtime changes.

Response: **true**. This permits one backup-preserving normalization for this
provider PR, not later slices. The driving owner retains the original response
and actual-use evidence; all independent holds and publication gates remain.

### Native validation prerequisite

The operator approved a bounded test-harness correction after the inventory
branch's Linux native telemetry check read records but lacked the receiver's
final cost report. The approval question, verbatim:

> The required PR checks are green, but an additional Linux Bridge telemetry test fails: it reads records, then closes the receiver before the receiver writes its final cost report. This test is outside the inventory change, and I found no tracked flake exception. May I make a bounded test-harness fix through the normal source PR gates? This excludes runtime changes and any weakening of the assertions.

Response: **true**. This permits qualifying and correcting that fixture's
completion protocol through normal review and CI. It does not authorize
runtime changes, weaker assertions, installation or deployment. The suspected
close-versus-settlement race still requires source and consumer evidence; the
approval itself is not a diagnosis.

### Merge-author metadata

The operator confirmed the server-selected author email used by #14034 as
approved public metadata for this repository's GitHub-generated merge commits.
Locally authored commits continue to use the verified no-reply address.
This confirmation does not approve any other address or repository, account
settings changes, or shared-history rewrites. The driving owner retains the
exact question and affirmative answer.

### Native validation and release source prerequisites

Source: the authenticated operator's `prerequisite_source_scope` chooser.
The tool supplied no exact response timestamp. Question, verbatim:

> ThomasMichon/copilot-extensions#14329 is approved and required CI passes. Two prerequisites outside the Bridge source slice remain:
>
> 1. An additional Windows job timed out in Dispatch’s 49-task telemetry fixture. The local probe exhausted its 600-second preparation/execution budget, so it did not confirm or clear that failure.
> 2. Normal release is blocked by ThomasMichon/copilot-extensions#14331: the materializer rejects an embedded library with two legitimate packages.
>
> May I take on these source prerequisites, including diagnosis, fixes, relevant tests, normal PR review/CI, rebases and revalidation after reviewed corrections until the selected gates clear? I will preserve the workload, assertions and timeout budgets. All Driver-core, installed-runtime, installer, receiver, queue, credential and resource holds remain. No CI bypass is included.

Response: **`both`**, selecting **Resolve both prerequisites through normal
source gates (recommended)**. The offered alternatives selected Dispatch alone,
materialization alone, or the unchanged Bridge scope. The driving owner retains
the original chooser and response.

This authorizes source qualification and directly relevant corrections for
Dispatch's native telemetry validation path and the release materializer's
multi-package rejection, with the stated normal delivery and revalidation
follow-through until those gates clear. Keep local runs serial under their
existing budgets; preserve all 49 task requests, assertions and timeout bounds.
Do not remove legitimate library packages to satisfy the materializer.
Existing owners retain their source/resource custody; reconcile any overlapping
fix rather than opening a competing change. No Driver-core change, installed
runtime or service intervention, installer operation, receiver enrollment,
queue replay, credential/access change, private-worker activation, claim
override, review bypass outside the normal resolved role, or CI bypass is added.

### Native telemetry fixture budget amendment

Source: the authenticated operator's `validation_budget_scope` chooser in the
continuing Bridge root assignment. The tool supplied no exact response timestamp.
Question, verbatim:

> ThomasMichon/copilot-extensions#15031 is approved. Required source CI and the selected Bridge packets pass on Linux and Windows. The wider Windows job timed out in Dispatch setup and its 49-request telemetry test. Focused controls pass; the 48 measured requests take about 2 seconds, with variable application setup.
>
> Your earlier approval explicitly preserved timeout limits. May I make reviewed per-test deadline corrections for these native telemetry fixtures, while retaining the 120-second packet cap, 600-second plugin cap, all 49 durable requests, metrics, assertions and normal review/CI? I would start with a 60-second test deadline. This covers subsequent corrections and revalidation until qualification completes; it adds no runtime or deployment authority. Earlier failures remain recorded under the original limit.

Response: **`reviewed-budget-corrections`**, selecting **Allow reviewed
native-validation budget corrections (recommended)** over **Keep current
deadlines and continue diagnosis**.

This amends the earlier per-test timeout constraint for the named native HTTP
telemetry fixtures. It covers reviewed corrections and normal revalidation until
qualification completes, not a revision-pinned or one-attempt run. The initial
candidate is 60 seconds per affected test; the existing 120-second packet,
600-second plugin and CI job caps remain unchanged. Preserve all 49 durable
requests, measurements, assertions, required source checks and review.
Earlier failures remain failures under the original 30-second test limit; a
passing revised qualification does not erase them or prove a runtime defect.
No Driver-core, unrelated tooling, runtime, rollout, queue, enrollment,
credential, private-worker or resource-custody authority is added.

### Complete-source archive publication prerequisite

Source: the authenticated operator's `archive_prerequisite_scope` chooser.
The tool supplied no exact response timestamp. Question, verbatim:

> Both Bridge changes are merged and pass their source checks, but normal release is blocked. The complete-source archive contains 537,283,114 bytes—412,202 bytes above its 512 MiB limit. No file exceeds the per-file limit. This is a new prerequisite, separate from the previously approved materializer fix (ThomasMichon/copilot-extensions#14421).
>
> May I diagnose and fix this archive-publication prerequisite through normal source review, tests and release gates? This can include a reviewed revision to the bounded archive contract if needed. I will preserve complete source content, existing owners and all runtime, receiver, replay and resource holds. No CI bypass or local rollout is included.

Response: **`source-fix`**, selecting **Authorize the bounded source fix through
normal gates (recommended/default)**. The alternative retained the Bridge-only
scope and left this prerequisite blocked. The driving owner retains the
original chooser and response.

The measured 537,283,114 bytes are the expanded candidate Git tree, not the
compressed archive; retain the question unchanged above. This approval permits
source diagnosis, directly relevant corrections and tests, normal review,
required CI, merge and normal release follow-through. A reviewed bounded
archive-contract revision is included if needed, not a blind limit increase
or removal of complete source content. Reconcile existing repairs before
implementation; their authors retain custody. All Driver-core, installed
runtime/service, installer, receiver, enrollment, retained-message replay
(under any key), credential/access, private-worker, frozen-source and resource
holds remain. No CI bypass or local rollout is included. No revision pin,
one-attempt limit, count cap or expiry was specified.

### Owned Bridge PR commit-attribution repair

Source: the authenticated operator's `attribution_repair_scope` chooser.
The tool supplied no exact response timestamp. Question, verbatim:

> The managed publisher opened ThomasMichon/copilot-extensions#14549, but its squash changed the commit identity and removed both required attribution trailers. The tested code is unchanged.
>
> May I repair commit attribution on my Bridge PRs by preserving backup refs, amending or recommitting identical source trees with the approved public identity and both trailers, then using the normal managed push, review and CI gates? This excludes source discard, default-branch history changes, tooling changes and runtime actions.

Response: **`effort`**, selecting **Authorize attribution repair for owned PRs
in this Bridge effort (recommended)** over the narrower current-PR option and
the unchanged-history option. This class-level approval covers this author's
Bridge PRs for this effort, not another contributor's branches or unrelated
work. Preserve backups and identical complete trees across each attribution
normalization. Normal managed publication, exact owned head leases, review,
required CI and native qualification remain mandatory. No source discard,
default-branch history change, tool-source repair, runtime action or retained
hold is lifted. No revision pin, count cap or expiry was specified.

### Reader-first stored-stop compatibility

Source: the authenticated operator's `stored_stop_compatibility` chooser.
Question, verbatim:

> The stored-state review found a rollback conflict: the proposed stop token requires explicit resume, but released older readers can ignore that meaning and resume on send. No existing guard prevents this before effects. Which compatibility approach should this effort use? I recommend reader-first staging. All options keep normal source review, tests and CI; none authorizes installation, service changes or queue replay.

Response: **`reader-first`**, selecting **Stage reader support, then enable stop
writes after a reviewed rollback-support transition (recommended)**. The
alternatives retained existing rollback readers until a compatible adapter was
proved, or deferred stop writes while continuing other Bridge source work.

Deliver reader support first with production stop writes disabled. Qualify the
stored contract through real serialization and supported prior/rollback readers
before enabling the writer in a later reviewed source stage. Do not infer that a
source release upgraded installed readers, declare a support window closed by
fiat, or substitute package identity for contract support. All existing
Driver-core, installation, service, enrollment, replay, credential, private-worker
and resource holds remain. Normal source review, required CI, native
qualification and release gates still apply.

### Root completion and owner-coordinated Bridge rollout

Source: the later authenticated operator completion directive, whose public-safe
root wording is quoted in Goal. The existing author retains source custody and
the current validation and work in progress. Relevant source fixes, tests, normal
review, required CI, merge and Main release remain assigned. After source
delivery, coordinate authorized Bridge rollout through the retained installer
and per-host owners; do not make a blanket service or agent restart.

Preserve a host owner's ongoing self-repair and coordinate rather than overlap
it. Separate transport receipt propagation and launch-settings work retain their
own owners and acceptance gates. Do not remove identity checks to hide a
transport fault, or enter another author's launch-settings lane.

This amendment changes the former source-only completion boundary, not the
independent custody, review or safety gates. It does not authorize blind prompt
replay, review or CI bypass, unknown-effect cleanup, credential or TLS bypass,
global authentication switching, or uncoordinated replacement of conversations,
receivers or services. Preserve prior source-freeze and resource holds outside
the newly assigned Bridge rollout. Public artifacts remain generic and contain
no private control-plane references or private topology.

The later delivery steer reaffirms this root and prioritizes actual delivery.
It reports a retained target owner's Bridge repair hold until a separately
owned runtime correction is proved or the operator grants a bounded exception.
Do not bypass that prerequisite, take its owner's custody, or infer clearance
from a merge, service replacement or health response. Route the observed
failure to its owner. Establish the exact blocked action and required proof;
if needed, prepare a resource-bounded exception request that preserves the
other owners, consumers and safety limits. The steer is not that exception.
The private control record retains the concrete target, owners and original
intake wording without publishing those private identifiers here.

The target owner also reports an existing operator-approved bounded rollout and
recovery class. Preserve that original grant and its accepted resource limit;
do not treat it as spent or implicitly revoked by a later delivery priority.
Reconcile the reported prerequisite with the existing class before asking for
generic release permission. An applicable earlier grant does not authorize an
unreviewed repair procedure or waive an independent owner or native safety gate.
The owner's held stance remains until that applicability is reconciled.
The retained owner subsequently confirms that its original approval applies,
withdraws the peer-added restriction and starts the supported native update.
This is reuse of the existing class, not a new grant or a waiver of independent
holds. Require its terminal result and preservation checks before adoption
verification; other host owners retain their own gates.

The operator then explicitly confirms the retained installer's authority to
install released Bridge updates for this goal, including restarts and retries
after fixes, until fleet proof is complete. For supported Main adoption, this
removes the reported dependency on separate runtime-repair proof. It does not
transfer installer custody or authorize unrelated repairs, receiver enrollment,
conversation replacement, queued-message replay, access changes or any other
excluded effect. The private control record preserves the original wording
and intake reference.

### Dedicated real-consumer validation

Source: the authenticated operator's `bridge_validation_scope` chooser.
The tool supplied no exact response timestamp. The original question and
response remain in the driving owner's private approval record because the
question names private deployment locations.

Response: **`dedicated-validation`**, selecting **Authorize dedicated CLI/ACP
validation and lifecycle follow-through (recommended)** over **Keep live
validation to existing eligible conversations; continue authorized source work**.

This authorizes dedicated disposable CLI and ACP conversations and managed
workspaces through the retained owners for this Bridge goal. It includes
create, list, send, read, stop, resume and end, retries after reviewed fixes,
and cleanup of resources created for validation. Each run has a 30-minute
limit, with at most one running validation conversation per hosting mode to
limit host load. This is a validation class, not a revision-pinned attempt.
Protected conversations, Bootstrap-retirement and installer-custody holds,
the disabled stop writer, credentials, required review and CI remain unchanged.
It does not authorize lifecycle operations on retained conversations, unrelated
source repair, unknown-message replay or cleanup of another owner's resources.

### Failed native-start custody hold

The owner-absence part of this historical hold is superseded by
**Original Core-owner restoration** below. Original-resource preservation and
the prohibition on replay remain current.

A later authenticated coordination return reports that no currently admitted
Core owner or accepted successor is established. Recovery and custody go to the
operator; a null head or non-live prior session is not an accepted handoff.
Preserve the original failed-validation key, journal and evidence **without
replay, cleanup, competing writer or assumed takeover**. The private owner
record retains the original intake wording and concrete resource identities.

The earlier successful non-force end is a recorded past outcome, not permission
for further cleanup or a replacement conversation. Existing source publication
and component-adoption authority remains bounded by this hold: independent
client delivery may continue only where the held state stays intact. No Core
source or runtime repair, ownership transfer or recovery is granted here.

### Original Core-owner restoration

A later authenticated coordination return confirms restoration of the original
Core head and resumption of the same native conversation under the existing
catalog-repair direction. This resolves the absent-owner blocker without a new
owner or takeover. The retained Core owner has the managed ACP native-initialize
failure as its next slice; this author resumes Bridge acceptance in coordination
with it. Core source remains with that owner.

The original failed-validation key and journal stay untouched, with no replay.
The resource creator retains the original workspace, saved evidence and
remaining disposition. Restoration is not native-start repair, new validation
admission, cleanup permission or a transfer of those resources. All other
authority limits, protected consumers and review and CI gates remain unchanged.

### Scoped manual evidence relay and source corrections

A later authenticated disposition reports that the coordinator woke the
original Core conversation and relayed the original evidence body and reply
address once. Core's catalog reads of the admitted messages returned only
receipt metadata. The evidence creator supplied its original body; the
coordinator's relay used no Bridge resend, cursor reset or restart. Core can now
read the creator's existing packet read-only and return its diagnosis.

This resolves that evidence route, not the underlying idle-submission, missing
message-body or qualified-address defects. They remain with this Bridge author
under the existing source assignment and normal review, test and release gates.
First reconcile current source and completed fixes; an older installed peer is
not proof that the same defect remains in current source.

The reported pane action does not authorize this author to repeat it, replay
messages, read held evidence, change Core source, allocate another native or
repair a runtime. Remote Bridge adoption stays with its retained maintainer and
resident-policy gate; installer custody remains untouched. All other authority
limits and holds remain unchanged.

## Plan

### Phase 1 - Review the contract and capture the inception

- [x] Claim #13811 and identify #13797 as an independent prerequisite and owner.
- [x] Reconcile the driving worktree's charter and earlier unfinished objectives.
- [x] Publish and merge this effort and the revised Bridge vision before implementation.
- [x] Inventory affected CLI/API consumers and declare the supported transition,
  compatibility aliases, capability selection and rollback behavior.
  The first slice adds `list`, `/bridges` and an opt-in source-union
  `live-sessions list`; existing `sessions`, `targets`, registration JSON and
  mutation selectors retain their meaning. See the
  [conversation contract](../../../plugins/agent-bridge/docs/target-inventory.md#conversation-inventory).

### Priority 1 - Attribute and fix queued idle delivery

- [x] Reconcile the current Bridge source and existing queue/extension owners
  before a bounded real sender/target reproduction.
- [ ] Capture original enqueue, idle transition, submission and consumption
  evidence separately; identify which side fails without replaying unknown effects.
- [ ] Fix any remaining Bridge-owned failure with focused regression tests and
  the normal source review, CI and merge gates, without editing Driver core.
  Account for the independently merged #13862 and #13883 without treating them
  as proof that every queued-input stall is resolved.
- [ ] Repeat the real consumer flow through an authorized validation lane and
  record any installed-adoption boundary separately from source completion.
- [x] Reconcile the observed idle steering failure with current receiver source;
  qualify any required correction without replaying the original messages or
  treating a manual wake as native delivery evidence.
  The 0.9.503 receiver's single native lane, history-only consumption match
  and non-offered head hold explain the signature. #13862, #13883 and #14038
  address them and are released from Bridge `0.9.518-dev1`; #13770 was
  already in the failing receiver. The
  required correction is installed adoption on that receiver; its actual cause
  remains unconfirmed
  ([record](journal/2026/12.02-idle-steering-reconcile.md)).

### Phase 2 - Prove one truthful bridge inventory

Source implementation and contained consumer qualification landed in #14034.
Installed fleet adoption is not claimed.

- [x] Consolidate ordinary discovery on `list --active --fleet --json`, with one
  conversation representation across CLI, ACP and venue-backed hosts; deprecate
  `live-sessions` through a documented, compatible alias transition.
- [x] Derive active status from the Copilot process currently serving the exact
  native conversation. Refuse activity credit from an orphaned extension,
  replaced session or stale managed frontend, and retain unknown evidence.
- [x] Expand declared-fleet listing through the existing venue/provider owners,
  including CDEs, with independent freshness, explicit unavailable coverage and
  configured exclusions; do not treat unreachable hosts as zero conversations.
- [x] Reconcile status and inactive reasons with the existing lifecycle and JSON
  contracts, then prove current and prior consumers before migrating the default.
  Source implementation and contained qualification merge in #15183 as
  `3b3604a8b13b`. Normal Main release, owner-coordinated adoption and actual
  fleet-conversation acceptance remain in Phase 5 and the Validation Plan.
- [x] Implement the canonical bridge projection over existing owner records:
  one current or last-assigned conversation per worktree, including dormant
  session-backed worktrees and live anchors, without requiring registration.
- [x] Add the project/CWD/repository-binstub-scoped list and machine, project,
  namespace, lifecycle and live filters, with always-emitted status and cached
  title/disposition/activity, hosting/transport, location and creator/controller.
- [x] Retain independent source completeness, freshness, liveness and control
  evidence; missing metadata and failed registration must not disappear as zero.
- [x] Compose remote registries, managed ACP conversations and standalone hosts
  across the configured five-host fleet, retaining host-qualified routes and
  explicit unavailable-source evidence.
- [x] Prove the source CLI against a mixed isolated consumer fixture before
  promoting this slice through its required checks and source PR.
- [x] Qualify and release the passive cold-cache identity correction and exact
  native-head join, retaining degraded source evidence and all liveness,
  conflicting-scope and effect-owner boundaries.
  Source #15016 and normal Main promotion #15022 are verified. All ten released
  content paths and the complete logical admission match Bridge `0.9.590-dev1`;
  installed adoption remains separate.
- [x] Qualify and release compatible degraded-identity retention for exposed
  project discovery, not only inventory-only sources; preserve good snapshots,
  explicit current-refresh refusal and independent liveness/control evidence.
  Source #15031 and normal Main #15039 are verified in Bridge `0.9.591-dev2`;
  installed consumer validation remains separate.
- [x] Prove the exposed-source correction through retained-owner adoption and
  real scoped native-ID/worktree-handle lookups, retaining degraded global
  coverage and independent liveness/control evidence.

### Phase 3 - Align selectors and separate potential targets

- [ ] Qualify bounded original-message body inspection for an exact message ID,
  preserving native identity, receipt history, existing observation semantics,
  explicit prior-provider limitations and the shared output bounds.
  Source #15241 is merged into `dev` as `b232570536`
  ([merge record](journal/2026/12.01-message-inspection.md#review-and-merge)).
  Its 18 released content paths match Main `bb46f21de412`, Bridge
  `0.9.612-dev1`, after promotion `46854033657` and #15251
  ([release record](journal/2026/12.01-message-inspection.md#release)).
  Installed consumers remain.
- [ ] Reconcile the failed qualified live-address return with current resolution;
  preserve explicit source failures, conflicting scope and exact native binding.
  Current resolution succeeds after the on-demand owner source is read. The
  earlier failure reported that unread source as `session_not_found`. Source
  #15260 reports it as 503 `owner_source_unavailable` and is merged into `dev`
  as `fbe8e27c08`
  ([merge record](journal/2026/12.02-qualified-address-owner-source.md#review-and-merge)).
  Its 4 released content paths match Main `72798aaa698e`, Bridge
  `0.9.613-dev1`, after promotion `46884999444` and #15275
  ([release record](journal/2026/12.02-qualified-address-owner-source.md#release)).
  Installed consumers and whether to read the owner source at start remain
  open.
- [ ] Align legacy live handles, automatic peer return and scoped session
  observation with the canonical owner identity when registration omits scope;
  preserve explicit conflicts, native identity and independent liveness, without
  enrollment or workspace/session lifecycle effects.
  Source #15048 is merged and all 18 authored blobs are verified. Its 12
  released content paths match Main `d4639662c7c1`, Bridge `0.9.592-dev1`,
  after normal successor promotion `46305765153` and #15058. All original
  admission nodes and the disabled production writer remain intact.
  The earlier verifier-initialization failure (#15056/#12078) is not erased
  or diagnosed by this later success. The retained owner reports preserved
  normal adoption. Subsequent consumer checks join the original native
  conversation to its workspace, project and machine, and a scoped exact
  lookup and bounded read succeed with explicit reduced observation fidelity.
  A local existing-conversation request/reply preserves the native identity.
  Cross-host inventory remains unavailable for selected sources; complete
  qualified-return and fleet acceptance remain required.
  The separately captured HTTP event-loop stall has a reviewed correction in
  #15092, verified in normal Main #15098. Owner-led adoption and real consumer
  revalidation remain required.
  The retained-native hosting correction and independent current-inbox controls
  merge in #15135 with exact-source review, CI and both native jobs passing.
  All six released content paths and the complete admission match normal
  Main #15151, Bridge `0.9.602-dev1`. Retained-owner adoption, actual ACP contact
  and full fleet acceptance remain separate.
- [x] Qualify the common exact identity selector and read-only `show` consumer
  over the negotiated provider contract before migrating effectful operations.
- [x] Qualify opt-in exact local read/wait observations over the existing bounded
  result owners, including native content origin and the shared deadline (#14227).
- [x] Qualify opt-in exact local ordinary sends through the existing managed
  turn and registered inbox owners, preserving unknown admission and legacy
  defaults (#14273).
- [x] Qualify and release the provider-first remote native-result operation
  over the existing carrier, with exact identity, shared bounds/deadlines and
  truthful prior-peer refusal, before migrating remote read/wait callers.
  The source foundation merged in #14329 and matches normal Main promotion
  `5fac4d477175` (#14363), Bridge `0.9.540-dev1`.
- [x] Qualify opt-in explicit-host CLI read/wait observations over the released
  HTTP/carrier provider, including remote post-snapshot registration checks,
  exact host/owner/native binding and prior-peer refusal (#14370).
- [x] Qualify and release exact keyed native prompt admission over one carrier
  attempt, preserving no-resume, request framing, original identity/key and
  refusal versus unknown admission (#14380). All 16 non-changefile paths
  match Main `88fc5bc7eca1`, Bridge `0.9.546-dev1`.
- [x] Qualify the additive HTTP native-prompt adapter and explicit client
  method, preserving one POST, exact binding, unknown admission and prior-peer
  refusal (#14397). All 15 non-changefile paths match Main
  `5cb8a030cf283f0249c8b0b783c471e6bb61def0`, Bridge `0.9.550-dev1`.
- [x] Qualify opt-in explicit-host managed ordinary sends after that release:
  exact host/owner/native/key admission, JSON/no-wait receipts and a bounded
  completed-turn text wait (#14404). Its runtime and test bytes match normal
  Main `b05bf87c6cd7`, Bridge `0.9.556-dev1`. Managed event streaming and remote exact registered
  inboxes need their own provider contracts; do not silently select them.
- [x] Qualify the provider-first exact registered-inbox carrier operation with
  one framed attempt, raw session/sender/key binding and truthful unknown
  admission (#14419). Its runtime and test bytes match normal Main
  `b05bf87c6cd7`, Bridge `0.9.556-dev1`; HTTP and ordinary CLI adoption
  remain separate qualification gates.
- [x] Qualify and release the additive registered-inbox HTTP adapter and
  explicit client method before ordinary CLI adoption. #14524 passes
  current-head review, required strict CI and both native jobs. Its source
  matches normal Main `859ea59968e2`, Bridge `0.9.558-dev1`, after successful
  promotion `45598981628` (#14547). The local strict timeout is not passing
  evidence; exact-source CI supplies the type verdict.
- [x] Qualify and release opt-in explicit-host registered-inbox ordinary sends.
  #14549 merged as `17f79f778e6532790b05b89e26a0c586a1e1da75` after approval,
  strict exact-source CI, eligible-unit coverage and both native OS jobs.
  Local whole-file strict checks and all 164 contained consumer/102 actor-free
  controls pass. All eight released content paths match Main
  `138d0ac9dbc43f05ed843c372c6053052290d195`, Bridge `0.9.561-dev1`,
  after normal promotion `45625102510` (#14564).
- [x] Qualify and release plain send/read/wait defaults over the released exact
  selector, preserving an explicit legacy escape, specialized operations and
  truthful provider-rollback refusal without automatic fallback.
  Source #14572 is merged with passing review, required CI and native gates.
  Main `c230cde9b46f`, Bridge `0.9.569-dev1`, matches all 31 released content
  paths after normal successor `45752176044` and #14691. All 119 Bridge
  controls and the original source-unit census and budget are preserved.
  The earlier TTY occurrence remains under #14688/#12203/#12680; no fault
  repair, self-triggered retry or installed adoption is claimed.
- [x] Qualify and release identity-pinned workspace resume through existing
  native, keyed-retained and singleton lifecycle owners before migrating the
  common CLI selector. Preserve prior-peer refusal, one attempt, original
  history, pending handoff and unknown outcomes.
  Source #14705 merges as `f9243b29211a` after current-head approval,
  required source CI and both native OS jobs. All 17 published blobs match
  the confirmed merge. All 13 released content files match normal Main
  `e0a62de772b7`, Bridge `0.9.573-dev1`, after #14713 and promotion
  `45769032231`. All 142 Bridge controls and the complete original census,
  order, source bindings, helper coverage and budget are preserved.
- [x] Verify normal source release of the opt-in common-selector workspace
  resume caller. #14719 merges as `9fa4d16c9727` after current-head approval,
  resolved threads, required source CI and both native OS jobs. All 14
  published blobs match the merge. All ten released content paths match Main
  `ddf9a6ee0681`, Bridge `0.9.575-dev1`, with the complete original admission
  census and order preserved. No local rollout is authorized.
- [x] Qualify and release ordinary resume defaults over the exact provider,
  preserving explicit legacy selection, specialized writer/recovery contracts,
  the hosting choice and existing programmatic retained-resume producers.
  #14739 merges as `559d35587870` after current-head approval, resolved threads,
  both exact-source CI runs and both native OS jobs. All 13 published files
  match the merge. Local consumer, strict, source-effect and static checks
  pass. All nine released content paths match Main `c13efa6353e3`, Bridge
  `0.9.578-dev1`, after normal promotion `45826076819`; the complete
  11,204-node admission census and order remain preserved.
- [ ] Route the remaining ordinary send, read, wait, resume, stop and end selectors
  through the common bridge identity with equivalent ACP and Mux semantics.
  Local and explicit-host observations and sends, including ordinary defaults,
  are released; lifecycle selectors remain open. The opt-in registered
  consumer merged in #14549; its normal source release is verified in Main
  `138d0ac9dbc4`, Bridge `0.9.561-dev1`.
  The remote HTTP adapter merged in #14365 and matches normal Main promotion
  `a2c673b4b3ed`, Bridge `0.9.542-dev1`. Explicit-host CLI observations merged
  in #14370 and match Main `6cf7f63dadf6`, Bridge `0.9.543-dev1`.
  The carrier-only exact native prompt provider merged and released in
  #14380. Its additive HTTP admission adapter merged in #14397.
  Both providers' normal source releases are verified. Explicit-host
  managed sends merged in #14404; their normal release is verified.
  The exact remote registered-inbox carrier provider merged in #14419.
  Both changes are verified in normal Main `b05bf87c6cd7`.
  The additive registered-inbox HTTP adapter merged in #14524; its normal
  source release is verified in Main `859ea59968e2`. The ordinary CLI
  consumer's normal release is also verified; default migration and lifecycle
  consumers are the next source work.
  The existing remote create operation is not a prompt-submission fallback.
  Negotiate the serving daemon's
  capability on every attempt; pin host, result owner and native identity,
  retain bounds and the shared deadline, and preserve explicit prior-peer
  refusal. Do not select result-owner IDs from a different host's merged row.
  Legacy history, event-cursor, attention and workspace
  following remain unchanged until their replacement contracts are ready.
- [x] Release reader-first stored exact-stop support with production writers
  disabled, and qualify its serialized record and explicit-resume behavior.
  #14767's 25 published blobs match its merge. All 20 released content paths
  match Main `d2040f8cfee8`, Bridge `0.9.588-dev1`, after successful normal
  promotion `46237725105` and #15006. Serialized readers and real public/managed
  recovery controls pass. Writer activation and installed adoption are not claimed.
- [ ] Qualify and release the provider-first exact local managed stop operation
  after the reviewed rollback-support transition.
  Bind the persisted, in-memory and live-client native identities under the
  existing lifecycle owner; preserve workspace, history, pending prompts,
  background-work refusal and unknown teardown outcomes. The additive HTTP
  provider does not migrate CLI callers, reclaim Hosts or implement durable
  placement release.
- [ ] Separate potential placements from bridges, including empty worktrees,
  eligible roots, containers, CodeSpaces, configured ACP hosts and external
  endpoints, with occupancy and allocation behavior visible.
  The additive passive source merges in #15060 after current-head approval,
  resolved threads, required source CI and both native OS jobs. All 23 authored
  blobs match merge `1aec8de5cb0c`. It retains existing mixed inventory and
  creation callers. Missing history never means free; cached declarations
  require current owner admission. Main `0c4713e773ba`, Bridge `0.9.593-dev1`,
  matches all 19 released content paths after normal promotion `46332762222`;
  admission data and the disabled production writer remain intact. Installed
  adoption and complete placement coverage remain open.
- [ ] Keep dormant anchor history out of the default roster and provide explicit
  archive lookup through the existing retained-history owner.
  The opt-in `list --archived` source merged in #15446 (`63a941dbd33e`); see
  the [2026-12-05 journal](journal/2026/12.05-archive-lookup-merge.md). Main
  release and installed-consumer adoption remain open.
- [ ] Update CLI help, owning skill guidance and real consumers so namespace
  and cross-project discovery do not depend on prior agent knowledge.

### Phase 4 - Prove guarded creation and continuity

- [ ] Make new-worktree creation start a new session and existing-worktree
  resume select its prior session, honoring an authoritative legacy handoff.
- [ ] Enforce atomic active/last-assigned placement admission through the
  existing lifecycle owner; require explicit end before another creation.
- [ ] Preserve assignment on stop, disconnect, process loss and daemon restart;
  preserve conversation history when explicit end releases assignment.
- [ ] Default anchor-root creation to managed worktree allocation; require
  explicit anchor and scoped break-glass for direct or additional anchor use.
- [ ] Qualify the full new/list/send/read/stop/resume/end flow in isolated
  consumers without touching retained operator conversations.

### Phase 5 - Release, coordinate rollout and close the root

- [x] Resolve the approved Dispatch native-validation prerequisite in #14329:
  both native jobs pass with the original workload, assertions, timeouts and
  source/resource owners preserved.
- [x] Requalify the native HTTP telemetry fixtures with the reviewed per-test
  budget correction, retaining all 49 durable requests and aggregate caps;
  qualify the exact source on both native platforms.
- [x] Qualify the original multi-package emission prerequisite: #14339's
  materializer matches normal Main promotion `60abcf8e8e7c`. The separate
  #14349 source-resource follow-up and regression match Main `5fac4d477175`.
- [x] Resolve the approved complete-source publication prerequisite (#14421)
  through the existing repair owners and normal source/release gates,
  preserving complete source content and all independent holds. Existing
  #14437 supplies the separate archive/tree bounds; normal run `45562142976`
  publishes and reads back its admitted complete-source tree successfully.
  The separately owned release-scope policy in #14443 is not an implementation
  or content-removal authorization exercised by this effort.
- [ ] Run required targeted and cross-boundary checks, with explicit evidence
  and reasons for any unavailable validation tier.
- [ ] Complete documentation-impact review, changefiles and supported-contract
  migration notes, and drive all owned PRs through required review and CI.
- [ ] Verify actual release source and required packaged consumer closures.
- [ ] Reconcile the current inventory, resolver and lifecycle source and existing
  pull-request custody against the complete root, preserving independent owners.
- [ ] Coordinate authorized Bridge rollout with the retained installer and
  per-host owners after Main release; retain explicit unavailable coverage and
  do not overlap an owner's ongoing host repair.
- [ ] Prove real CLI and ACP inventory, durable-identity deduplication, handle
  resolution, supported reads and safe contact after rollout, including
  interrupted/resumed sessions and truthful native delivery/receipt states.
- [ ] Reconcile all Plan and Validation Plan items, publish the Done/archive
  disposition and finalize only this effort's eligible source worktrees.
- [ ] Return the driving worktree to its explicitly retained earlier objectives;
  do not infer their completion from this source delivery.

## Validation Plan

- [ ] Exact admitted-message inspection returns the original bounded body and
  truthful receipt state without submission, acknowledgement, cursor movement,
  alias following or a native lifecycle effect.
  Merged source #15241 proves this with a real module-CLI subprocess against
  the Bridge application. It is released in Main `bb46f21de412`, Bridge
  `0.9.612-dev1`. Installed consumers remain.
- [x] Realistic source/process fixtures show no active phantom after a Copilot
  process changes native sessions while its extension survives. Stopped, failed,
  replaced and exited conversations retain truthful non-active or unknown evidence.
- [ ] The actual `list --active --fleet --json` parser/process/API flow joins CLI,
  ACP and venue-backed conversations without duplicates, preserves configured
  exclusions and reports CDE/provider failures and null/malformed source rows
  explicitly rather than claiming empty complete coverage.
- [x] The deprecated `live-sessions` alias and existing list/inspection consumers
  retain their documented compatibility during the reviewed transition.
- [x] A real sender and target prove queue admission, target idle observation,
  exact submission and eventual model-facing consumption without fresh-key replay.
  The [bounded local consumer](journal/2026/11.29-passive-scoped-inventory.md#bounded-local-idle-delivery-consumer)
  retains the original keyed message and native conversation. This does not
  prove older receiving messages, remote exchange or a specific patch's cause.
- [x] All configured five hosts contribute their independently observed registry,
  managed and standalone-host sources or an explicit source failure; remote routes
  name the owning host and never masquerade as local handles.
  The selected-host read retains explicit unavailable coverage. It does not
  replace the remaining rollout and actual fleet-conversation acceptance gate.
- [ ] Mixed owner evidence produces one bridge per workspace conversation,
  including running headed hosts with missing registration, dormant worktrees,
  live anchors, independent ACP/HTTP/WebSocket endpoints and unavailable sources.
- [ ] Sessionless workspaces appear only as targets; dormant anchors and
  archived history require explicit lookup; missing paths remain honest.
- [ ] Explicit project and repository entry points agree with CWD scope;
  machine/namespace/status/live filters preserve evidence and disambiguation.
- [x] Listing and inspection allocate no workspace, start/resume no conversation,
  enroll no receiver and perform no per-row transcript scan or service recovery.
- [x] Current/prior CLI and provider fixtures preserve supported syntax, JSON
  meaning, effects, capability refusal and documented rollback behavior.
- [ ] New worktree gets a new session; resume reaches the original session;
  pending legacy handoff never resurrects its predecessor.
- [ ] Concurrent create, active assignment, last assignment, unknown launch and
  daemon restart cannot admit a second bridge or lose original effects.
- [ ] Stop preserves assignment; explicit end releases it without deleting
  history; unrelated owners and original message IDs remain intact.
- [ ] Anchor allocation and both break-glass exceptions enforce repository
  eligibility and current custody before effects.
- [x] Reconcile five ordinary-inbox alias and retirement test expectations with
  the retained-input contract through the existing inbox owner. Preserve distinct
  legacy-row coverage and original native receipt ownership; do not weaken the
  implementation or required CI to make those assertions pass.
  #15241 keeps retained receipts on their admitting session and runs the four
  affected rename and retirement tests in retained and legacy modes. The
  direct legacy-row retirement test keeps its assertions. At `dev`
  `b4aff8aaf8`, the receipt, cutover and result-snapshot files pass all 295
  tests.
- [x] Focused unit/Node tests, Python lint/typing, install-contract and required
  source CI pass for the exact published source.
  #15183 qualifies all 11,507 admitted units, 18 changed Python files on both
  analysis targets and both native consumer jobs. No Node code changes.
- [ ] Real parser/process/API consumers and practical fresh-state/clean-room
  controls pass; record any unavailable live external lane without claiming it.
- [ ] Reviewed source is merged and released; no unapproved local rollout or
  earlier receiving acceptance is reported as complete.
- [ ] The authorized, owner-coordinated Bridge rollout and real consumer path
  satisfy Root acceptance; zero Host count never substitutes for the CLI
  registration census, and unreachable sources never become false empty results.

## Proposal

Use the existing target projection and owner adapters as the starting point.
Keep the bridge inventory, potential placements and retained archive distinct.
The public vocabulary converges on bridges; internal session storage need not
be renamed solely for presentation. Compatibility adapters are transitional,
not another permanent public discovery path.

## Journal

Dated pages retain every original journal entry.

- [2026-12-07](journal/2026/12.07-bridge-footprint-guard.md) - Bridge footprint trim on Main, footprint guard merged, measured update pending.
- [2026-12-06](journal/2026/12.06-bridge-0.11.19-rollout.md) - Bridge 0.11.19 rollout, freshness blocker and payload-trim direction.
- [2026-12-05](journal/2026/12.05-archive-lookup-merge.md) - Explicit archived-conversation lookup review corrections and merge.
- [2026-12-02](journal/2026/12.02-idle-steering-reconcile.md) - Idle steering failure reconciled with current receiver source; installed adoption qualified.
- [2026-12-02](journal/2026/12.02-qualified-address-owner-source.md) - Qualified live-address return, unread owner-source correction and merge.
- [2026-12-01](journal/2026/12.01-message-inspection.md) - Bounded original-message inspection, retained source corrections, merge and release.
- [2026-11-30](journal/2026/11.30-acp-hosting-and-admission.md) - Failed dedicated ACP run, deadline disposition and retained-hosting/admission correction.
- [2026-11-30](journal/2026/11.30-registry-read-stall.md) - Registry-read stall correction, source merge and pending owner-led revalidation.
- [2026-11-29](journal/2026/11.29-passive-scoped-inventory.md) - Passive cold-cache counterexample and exact native identity correction.
- [2026-11-26](journal/2026/11.26-identity-pinned-resume.md) - Exact-resume merge, qualification and source-release return.
- [2026-11-26](journal/2026/11.26-exact-managed-stop.md) - Exact managed-stop qualification and unknown teardown boundaries.
- [2026-11-25](journal/2026/11.25-default-selection-review.md) - Default-selector review corrections and consumer qualification.
- [2026-11-24](journal/2026/11.24-remote-results-and-validation.md) - Result bounds, delivery and validation.
- [2026-11-23](journal/2026/11.23-exact-observations-and-sends.md) - Exact inspection, observations and sends.
- [2026-11-22](journal/2026/11.22-inventory-and-selectors.md) - Fleet inventory and selectors.
- [2026-11-21](journal/2026/11.21-inception.md) - Initial scope and coordination.
