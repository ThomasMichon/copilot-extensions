# Efforts — copilot-extensions

This tree holds active implementation campaigns for copilot-extensions. An
effort connects standing vision intent and GitHub issues to a phased plan,
participants, validation, and an append-only journal. The canonical lifecycle
and schema come from the `efforts:planning-efforts` skill; this page only binds
that pattern to this repository.

## Active effort index

The [agent-modules proposal](active/agent-modules/README.md) specifies
guidance for repository setup, isolated development, behavioral qualification
and application composition under #18093. It does not register a plugin.

The [Native ADO Worker Credentials](active/native-ado-worker-credentials/README.md)
plan addresses #16470 through the existing credential owner and native publication
path, with immutable worker policy and separate rollout authorization.

The [Committed Project Controllers](active/committed-project-controllers/README.md)
proposal covers only pinned source execution for an opted-in bare-anchor
controller under #10377. It preserves existing update custody and fail-closed
behavior; no installation or deployment is included.

Installer/update campaigns and bug-fix slices, including already-active work,
must cite and evaluate their objective and completion/validation gates against
[authoritative runtime replacement](../visions/installer/README.md#authoritative-runtime-replacement).
Incoming readiness plus complete current selection defines installation success;
best-effort old recovery and retirement are separate. Preserve automatic/manual
classification, user state and session keepers, and protect the then-current
generation during central-only cleanup. Record remaining adoption work without
rewriting historical journal evidence or treating a source merge as rollout.

For the connected fresh-install/update delivery sequence, use the existing
[Source-Managed Runtime Installs convergence map](active/source-managed-runtime-installs/installation-convergence.md).
It links artifact/profile, Manager/onboarding, staging/sequencing, lifecycle,
observability and upgrade-acceptance owners without merging their custody or
declaring their remaining gates complete.

The [foreground-update and independent-service-startup amendment](active/source-managed-runtime-installs/update-service-lifetimes.md)
adds the current lifetime requirements to that map and its associated active
efforts. Ordinary updates remain cancellable with their callers; accepted
service setup/start and retained daemon trees survive caller cleanup. Historical
background-driver credit and completed efforts are not qualification of this
new behavior, nor permission to resume held implementation or deployment.

| Effort | Status | Coordination |
|--------|--------|--------------|
| [Agent-Logger Agentic Analytics & Corpus Normalization](active/agent-logger-agentic-analytics/README.md) | Draft; historical corpus normalization, `v3` behavioral analytics, pluggable outcome joins, and 3-stage tiered multi-model evaluation proposal | #17008 · #16994 · #16995; independent per-phase PRs to `dev`, builds on #16939 (`--profile analysis`) and #16940 (`analytics`), no runtime rollout |
| [Declarative Podman Fleet & Prose-Only Plugins](active/declarative-podman-fleet/README.md) | Active; vision, patterns, and 6 dispatchable sub-efforts (`A`–`F`) authored for review | Independent per-sub-effort PRs to `dev` (Wave 1 parallel: A/B/D/E -> Wave 2: C -> Wave 3: F); composes `linux-role-fleet`, `podman-runtime-and-image-sources`, and `vault-service` without replacing existing owners |
| [MCP, Vault, and Footprint Convergence](active/mcp-vault-footprint-convergence/README.md) | Active; visions aligned, multi-repo Vault, owner-repo MCP + sanitized `PATH`, and footprint doctor/maintenance queue slices queued | #16619 · #15886 · #15957 · #16008; independent per-slice PRs to `dev`, preserving native custody and fail-closed gates |
| [Historical Receiving-Proof Reconciliation](active/historical-receiving-proof/README.md) | Active; reviewed receiving and coordinator ownership accepted, historical proof remains open | #15448 from #7556; exact 36 leads and wider closure/procedure proof; source/copy/resource holds retained, no implementation or rollout |
| [Discoverable Command Errors](active/discoverable-command-errors/README.md) | Active; shared error/trace owners and initial launch/setup scopes merged; complete command-family and launch/resume tracing, release and installed discovery remain open | #14336 under #8377; preserves #8370 installer and #8375 launch-attempt owners |
| [Origin-Scoped Telemetry Routing](active/origin-scoped-telemetry-routing/README.md) | Active; planning accepted and P1 policy composition implemented in source, origin admission and producer convergence next | #14021/#14277; preserves #13545 predecessor and #7935/#5900/#10873, update and configuration owners; no installed activation or rollout |
| [Unified Bridge Inventory and Lifecycle](active/unified-bridge-inventory-and-lifecycle/README.md) | Active; inventory and common selectors released, remaining lifecycle and real consumer qualification open | #13811; source delivery and authorized owner-coordinated Bridge rollout; existing workspace, Driver, installer and venue owners retain custody |
| [Bridge Inventory Freshness](active/bridge-inventory-freshness/README.md) | Active; reporting contract and live feed slices in order | #16765; separates per-source freshness from reachable fleet coverage, then delivers push updates without SSH sweeps; no rollout |
| [Worktree Dehydration](active/worktree-dehydration/README.md) | Active; Phases 1–5 merged, promoted to main, and Windows (including hosted native PSMux+Bridge concurrent-resume `run 52965117447`) + WSL2 Linux storage/latency/controls/agenda-doctor qualified; Linux `tmux` PTY concurrent-resume remains open | #13781; #13790 -> #13783 -> #13784 -> #13785; preserves existing data, lifecycle and roster owners; no live rollout |
| [Orphan Task Adoption](active/orphan-task-adoption/README.md) | Draft; complete four-stage controller adoption for existing headless ACP and bare scripted tasks, planning only | #3443; preserves #7237's distinct relationship owner and all existing task/workspace/provider/credential custodians; no launch, takeover or rollout |
| [Local Service Transport](active/local-service-transport/README.md) | Draft; native-first transport and independent complete rendezvous parser/cleanup plan | #54 and #5904 remain OPEN; preserves #4040's unresolved Bridge policy and all existing component/custody owners; no implementation or rollout |
| [Shared Repository Context](active/shared-repository-context/README.md) | Draft; versioned in-process reader and complete registry-default receiving proposed before implementation | #12920 remains OPEN; preserves #12042/#12681 native-default and #12900 cache owners, Worktrees writes/cell authority; no rollout |
| [Consumer Telemetry Sink Adoption](active/consumer-telemetry-sink-adoption/README.md) | Draft; command-only configuration, bounded delivery, real producer adoption and release sequence | #13545; preserves #7935/#5900 and producer custody; HTTP and adopter rollout remain separate |
| [Retained Inbox Message Evolution](active/retained-inbox-message-evolution/README.md) | Draft; versioned migration and nonblocking enrollment proposal before implementation | Bounded #1460 retained-message slice; existing receiver, receipt and broader contract owners preserved; no rollout |
| [Bridge Queued Steering](active/bridge-queued-steering/README.md) | Active; receipt-preamble and machine-wide catalog source slices merged; exact selected-runtime model-input evidence and duplicate-safe timed fallback remain | #6394/#11800; preserves #12487/#11448/#11445 and #10765 owners; no installed rollout or container-auth takeover |
| [Compatible Agent Messaging](active/compatible-agent-messaging/README.md) | Draft; compatibility-first ordinary send contract before implementation | #12487; existing Bridge/Driver, receipt and discovery owners retained; no implicit resume or rollout |
| [Task Relevance Reconciliation](active/task-relevance-reconciliation/README.md) | Active; source retirement and observation fences accepted; owner/cohort closeout, compatibility and adoption remain | #12274; existing queue, wake, session and workspace owners; no runtime activation |
| [Latest Waiting Update](active/latest-waiting-update/README.md) | Done; reviewed queue source merged and actual Main release verified; pending archive | #11985 under #7758; existing execution, component provisioning and maintenance owners retained; no rollout |
| [Launch Observation Regressions](active/launch-observation-regressions/README.md) | Active; legacy mux caller corrections and readiness-only scope proposal | #11722; preserves #11564/#11718 mux owners, admission and operational holds; no rollout |
| [Derived Disk Hygiene](active/derived-disk-hygiene/README.md) | Active; bytecode, scratch and claim-engine slices merged; guided cleanup delivery, producer/lock integration and rollout observation remain | #10968/#10965/#10966/#10967; independent per-track PRs, no automatic finalize deletion or unapproved cleanup/rollout |
| [Bridge Delivery Status](active/bridge-delivery-status/README.md) | Draft; model-facing receipt and coalesced host subscription proposal before implementation | #11448; preserves #6394 inbox, #11445 registration and #11298 roster owners; no rollout or peer-session repair |
| [Podman Runtime and Image Sources](active/podman-runtime-and-image-sources/README.md) | Active; initial driver and native Linux SSH/Windows-client lifecycle qualified; source publication next | #11386; existing runtime-driver, fleet/lease and credential owners retained; native fixtures separately authorized, no shared rollout |
| [Installed Manager TTY Qualification](active/installed-manager-tty-qualification/README.md) | Done; Main gate activated and actual frozen-candidate installed-TTY evidence admitted before successful publication and merge; pending archive | #11377; extends existing #3336/#7529 qualification, preserves native and launcher owners; no operator rollout |
| [Owned Codespace Capacity](active/owned-codespace-capacity/README.md) | Active; admission and first stopped-venue sequential consumer merged; generation-qualified recovery proposal and release/consumer qualification open | Bounded #4187/#11343 slice; preserves recycler, capture and owner-wave integration owners; no live cleanup or rollout |
| [Bridge and Dispatch Worker Contract Qualification](active/bridge-dispatch-worker-contract-qualification/README.md) | Draft; handoff proposal, no implementation claimed | #6467/#3556/#7268 existing owners; #11106 result bindings and #11108 effective profiles; no new driver or rollout |
| [Inactive Worktree Relocation](active/inactive-worktree-relocation/README.md) | Active; qualified native-Windows first slice merged in #10943; broader acceptance/adoption open | #10879; mixed roots and broader inactive continuity; existing owners retained, no live migration or rollout |
| [Maintainer Vision Adherence Review](active/maintainer-vision-adherence-review/README.md) | Active; public lens and paired skill proposed | #10864; existing vision/pattern/conformance and review owners retained, no runtime rollout |
| [Machine Health Heartbeats](active/machine-health-heartbeats/README.md) | Active; local report and configuration-only adoption complete, portable-preference amendment before code | #10873; native configuration/binding/domain owners retained, no new daemon; carrier and activation separately gated |
| [Copilot Driver Core Refactor](active/copilot-driver-core/README.md) | Active; reviewed plan #10807 accepted, headless core and first real caller flow next | #10765; standalone core and all caller convergence, existing component owners retained, no shared rollout |
| [Portable Bridge Receiving Support](active/portable-bridge-receiving-support/README.md) | Active; ACP source merged, canonical mux/driver composition next | #10636; canonical policy, Session Host, remote-driver and Manager launch composition; existing owners retained, no guest-suite upgrade or rollout |
| [MCP Session Generation Handover](active/mcp-session-generation-handover/README.md) | Active; internal providers merged; caller lifetime, ordinary adoption and installed acceptance open; observer coupling withdrawn | #10652/#6389 incoming readiness and fresh execution; #10653 protected retirement; #10486 session-preserving reattachment; existing owners retained |
| [Fixture-Scoped Native Observation](active/fixture-scoped-native-observation/README.md) | Active; independent SDK root-only source foundation, native qualification open and further instrumentation held | #10925; SDK-owned case/source admission, original lifecycle and self-profile retained; no MCP prerequisite or calibration transfer |
| [Installer Upgrade Recovery](active/installer-upgrade-recovery/README.md) | Active; incoming-inspection source and prepared Windows consumer qualified, broader recovery acceptance open | #10377; latest explicit entry must recover affected prior footprints; existing entry, sequencing, construction and lifecycle owners retained; no rollout |
| [Copilot CLI Live Controls](active/copilot-cli-live-controls/README.md) | Active; native controls qualified, implementation review and release pending | #10149; preserves native updater, active sessions and isolated execution controls |
| [Precomputed Hook Guard Map](active/precomputed-hook-guard-map/README.md) | Done; source released and installed Windows consumer accepted | #10031 startup/cutover and #10032 native UNC/non-Windows qualification remain open; bounded Git identity, missing-map fail-open, no hook-triggered topology acquisition |
| [Python Static Type Safety](active/python-static-type-safety/README.md) | Active; source/candidate gates established, incremental strict admission | #9807; [coverage tracker](active/python-static-type-safety/coverage.md) records library/plugin/service/tool lockdowns; existing owners retained, no runtime rollout |
| [Model-Guided Skill Selection](active/model-guided-skill-selection/README.md) | Active; native SDK witnesses and model preflight recorded, guided comparison and implementation pending | #9809; existing customization, SDK and model-policy owners; no parallel catalog or shared rollout |
| [Startup-Only Guidance](active/startup-only-guidance/README.md) | Active; declarations released, approved adoption held on installer prerequisites | Bounded #5993 follow-up; preserves periodic sync, existing delivery/native owners and separately owned #9489 repair |
| [PR Review Workspaces](active/pr-review-workspaces/README.md) | Active; SDK source accepted, CLI observer adopter planning | #9535; successor PR plugin/service cache, existing #6007/#7188 and #7051 owners retained; no rollout |
| [Native Startup Prompts](active/native-startup-prompts/README.md) | Active; ordinary cold-launch consumer #9374 merged, native POSIX/full-mux and installed qualification remain | #9364; preserves #7116/#8375/#7942/#8669/#5579 owners; no rollout or retained-session restart |
| [Dispatch Reversible Action Controls](active/dispatch-reversible-action-controls/README.md) | Active; controls and task-recovery suite released; installed/native qualification open | #9334/#9636; reuses existing lifecycle owners; live adoption and action authority remain gated |
| [Cached Source Wheel Assembly](active/cached-source-wheel-assembly/README.md) | Active; source reuse qualified, release-first ordinary consumer amendment proposed before implementation | #9290; preserves #8873/#8949 verification, #5851 staging, #6937/#6941 release locks and #9453 producer ownership |
| [Consolidated Core Runtime Bundle](active/runtime-bundle/README.md) | Draft; reviewed composition contract before isolated artifact/CLI proof | Core composition only; reuses #6937/#4876/#6234/#6707 owners, no new authority or rollout |
| [Leased Daemon Instances](active/leased-daemon-instances/README.md) | Active; original custody source delivered, compiler-free Python amendment reviewed in #9120; replacement open | #8403; preserves identity, leases, descendant settlement and installer owners; no rollout |
| [Instruction Source Resolution](active/instruction-source-resolution/README.md) | Draft; review the compatibility repair before implementation | #9097; effective enabled-source verification, exact generated output, unchanged trust/maintenance boundaries; no rollout |
| [Incremental Indexing Delta Pipeline](active/incremental-indexing-delta-pipeline/README.md) | Active; shared delta seam and normal-round reuse slice, complete acquisition/store/adoption gates open | #9023; preserves #4222/#4220/#8733/#5302 correctness owners; generic engine first, consumer adoption separate |
| [Large-Corpus Session Sync](active/large-corpus-session-sync/README.md) | Draft; reviewed plan before bounded accounting and scheduled-consumer changes | #8735; follows delivered #8460/#8688 without disabling accounting |
| [Vault Service](active/vault-service/README.md) | Active; bounded existing-service federated-relay slice admitted, complete transaction/platform acceptance retained | #8729; Controller-owned conduit, Vault service/provider/consumer flow, existing custody and native owners retained; no rollout |
| [Installation-Independent Sessions](active/installation-independent-sessions/README.md) | Active; copied shells/current handlers merged, finite native seed boundary in progress; per-worktree concurrency and two-cycle live acceptance open | #8669 / #8864; retains #5579 and installer/updater owners; selected-host rollout gated |
| [Native Anchor Custody](active/native-anchor-custody/README.md) | Draft; explicit current-custody claims proposal, no live repair | #4488 bounded claims slice; preserves contributor-owned #6009 and broader lineage/handoff scope |
| [Bounded Passive Git Observation](active/bounded-passive-git-observation/README.md) | Active; R1a local deadline only admitted, R1b/R2 remain gated | #7944/#7945; preserves roster/publication, resident-control/storage and broader #2619/#6086 ownership; no rollout |
| [Worktree Launch Attempt Journal](active/worktree-launch-attempt-journal/README.md) | Active; qualified native observations #8641 merged; joined readers/retention and installed proof open | #8375; protected 90-day prompts, attempt/outcome correlation, selected-machine inspection; preserves #6057 |
| [Ready Resident Prompt Receipt](active/ready-resident-prompt-receipt/README.md) | Active; delivery/control source slice, qualified backend and subject delivery remain gated | #7942; preserves receipt/roster owners and prohibits helper/lifecycle fallbacks |
| [Bridge Retained Runtime Restoration](active/bridge-retained-runtime-restoration/README.md) | Active; local producer/recovery and opt-in SDK source merged; remaining custody, native qualification and restoration open | #8063; specializes #7268 without substituting for Dispatch/adopter acknowledgement; no rollout |
| [Actions Dialog Isolation](active/actions-dialog-isolation/README.md) | Done (source scope); configuration and caller-refusal #8286 merged after approval and required CI | #7940 source complete; #7939 release/installed and #7935 native gates remain |
| [Producer Work Reuse](active/producer-work-reuse/README.md) | Active; bounded unwired foundation #8143 merged; R1b production integration remains gated | #7948/#7949/#7950/#5761 and retained #2110 declaration/health acceptance; no rollout |
| [Reconstructible Runtime State](active/reconstructible-runtime-state/README.md) | Active; G1/G3 source slices merged; bounded compatibility consumer proposal, no historical runtime execution | #7947; preserves #1460 compatibility (including consolidated #1915) and #3761 ground-state ownership; no support floor, live rebuild or rollout |
| [Prompt Receipt Observation](active/prompt-receipt-observation/README.md) | Active; source-only acceptance recorded; SDK-host/refork, whole dispatcher, nominal performance, platform and installed qualification remain open | #7942/#3303; unchanged consumption authority; no installed rollout |
| [Performance Telemetry](active/performance-telemetry/README.md) | Active; producer and optional OTLP source merged; native, structured-signal and rollout acceptance retained | #7935 / #5900; preserves #7938/#7943 production owners and #5215 readiness |
| [Namespace Discovery Latency](active/namespace-discovery-latency/README.md) | Active; preference and selector/adopter slices merged, import experiment rejected; bounded Docker single-query proposal, complete discovery/release/rollout open | #5761 latency slice; preserves #3963/#5559 owners and broader diagnostics |
| [Coordinated Launch Maintenance](active/coordinated-launch-maintenance/README.md) | Active; scheduling-only #7788 released; selected installed launcher evidence recorded, running acceptance open; broker redesign is separately owned | #7694; independent #6859/#7833; preserves #6812/#6820/#7667 owners |
| [SSH Reverse Candidate Forward](active/ssh-reverse-candidate-forward/README.md) | Active; reviewed intent merged; finite SSH owner candidate and lifecycle review corrections in progress | #7720; complements #7719 publication without a second selector; actual OpenSSH/adoption remain separate |
| [Feed Construction Release Gate](active/feed-construction-release-gate/README.md) | Active; source-owner census, selected-extra constructor and structural result admission merged; authoritative native matrix and complete CI/promotion qualification open | #7529; preserves #3336/#6237 control and #7420/#7446/#7514 repair owners |
| [Acknowledged Execution Handoff](active/acknowledged-execution-handoff/README.md) | Active; source/test scope assigned, optional effect adapter construction first | #7268; coordinator integration and live adoption remain open |
| [Remote ACP Host Ownership](active/remote-acp-host-ownership/README.md) | Active; proposal and target-contribution prerequisite merged, qualified relationship claim integration next | #7237; existing session, claims and dispatch owners retained |
| [Agent Chat Graduation](active/agent-chat-graduation/README.md) | Active; installed client construction and portable container template qualified; selected setup, image/private realization and native/lifecycle gates open | #7238; scoped Chat adapter changes, existing fleet/service/session-host owners retained |
| [Conventional Fleet Connectivity](active/conventional-fleet-connectivity/README.md) | Active; snapshot source merged; profile convergence, Bridge derivation and release/rollout acceptance remain | #7206 under #63; #7527 source complete; preserves identity, profile and listing owners |
| [Dispatch Extension Catalog](active/dispatch-extension-catalog/README.md) | Active; execution authorized, amended-plan review precedes templates, mapped sources and client semantic parity | #7091; preserves #6379/#4959/#6283 owners |
| [Trusted Linux CI Offload](active/trusted-linux-ci-offload/README.md) | Active; pure existing-row backend selector/tests implemented; CI integration after #7164 and qualification/activation pending | #7122; preserves #6237/#3336/#1303 owners |
| [Bridge Derived Execution Identity](active/bridge-derived-execution-identity/README.md) | Draft; reviewed derivation contract before implementation | #7069; preserves #6987/#5839/#7057 owners |
| [Venue Plugin Staging and Registration Parity](active/venue-plugin-staging-parity/README.md) | Active; source-preserving local CLI/ACP and owned startup gate merged; SSH/privileged, live-container and release acceptance open | #5286, #5072; sub-effort of #954 |
| [Source-Managed Runtime Installs](active/source-managed-runtime-installs/README.md) | Active; Manager/Worktrees bounded fast path released; shared app contract, ideal sequence and per-app contribution matrix; remaining core and whole-flow acceptance open | #7028; #9990/#10024 initial pair; #3905, #7029, #7030; #9688 construction evidence; future plugin-source switch #7031 |
| [Supplementary Repository Installables](active/supplementary-installables/README.md) | Active; plan proposed (registration, roster, adopter admission, handler) | #17273; vision #11806; coordinates with Source-Managed Runtime Installs W1 |
| [PR Lifecycle Conformance](active/pr-lifecycle-conformance/README.md) | Active; Phase 1 evidence and contract proposed, adapter implementation and acceptance open | #7051; existing #2357 lifecycle ownership retained |
| [Third-Party Release Lock Inputs](active/release-lock-inputs/README.md) | Active; deterministic candidate inputs, review/CI open | #6937; approval/selection/admission remain with #4876/#6234/#6707 |
| [Manual Task Session Resume](active/manual-task-session-resume/README.md) | Draft; manual exit pause and explicit local CLI/mux resume, planning only | #6677; existing lifecycle/recovery owners retained |
| [Artifact Publication Boundary Hardening](active/artifact-publication-boundary-hardening/README.md) | Blocked; proposal merged, containing primary repairs and attested hosted publication still required | #6639; #6535/#6632 owners retained |
| [Continuous Worktree Reclamation](active/continuous-worktree-reclamation/README.md) | Draft; vision and implementation/performance plan only, execution separately authorized | #6620; preserves #1488/#1918/#3114, #6060 and #6471 |
| [Installer Transaction Admission Repair](active/installer-transaction-admission-repair/README.md) | Done; actual reviewed repair and all four released protocols verified, pending archive; no host rollout | #6463 |
| [Seasoned Dependencies and Transactional Installs](active/seasoned-dependencies-and-transactional-installs/README.md) | Active; declaration/resolver/construction source delivered; release, configured-feed lifecycle and deployed-candidate acceptance remain | #6476; existing #1181/#5472 owners and directly retained governed-build cases preserved |
| [Dispatch Fleet Reliability and Recovery](active/dispatch-fleet-reliability-recovery/README.md) | Active; bounded supervision, exact recovery and retained maintenance acceptance | #6467, #6470, #6471 and Plan/Validation/Journal; #6466 is historical category work; existing #6407/#6421 repair owner retained |
| [Runtime Operational Contracts](active/review-pipeline-operational-contracts/README.md) | Active; proposal/prerequisites merged, activation/readiness/Windows contracts and adoption open | #6274; existing Windows regression #6266 |
| [Configuration Backstage and Worker Instances](active/configuration-backstage-and-worker-instances/README.md) | Active; source-review inner loop delivered, installed acceptance retained | #6379 |
| [Main-Owned Workflow Control](active/main-owned-workflow-control/README.md) | Active; shared consolidation roadmap and owner-only local-provider review rescue proposed, gated implementation open | #6237; canonical audit/coordination lead, existing release/runner/portfolio owners retained |
| [Fleet Control V2](active/fleet-control-v2/README.md) | Active; identity/admission/reader prerequisites merged; provider/enrollment/integration/lifecycle open | #6236, #6240, #6241, #6443, #5862; existing #3761/#352/#5789/#6030/#6424 owners retained |
| [Lean Runtime Dependencies](active/lean-runtime-dependencies/README.md) | Active; proposal reviewed, dependency reduction | #6234 |
| [Resilient Update Sequencing](active/resilient-update-sequencing/README.md) | Active; reviewed, historical command migration and cheap finishing first | #6820; complementary to #6812 |
| [Process Slot Ownership](active/process-slot-ownership/README.md) | Active; reader-lifetime continuation | #3963; registry presentation separately #5559 |
| [Process Spawn Reduction](active/process-spawn-reduction/README.md) | Active | #6086 |
| [Private PR Source Attribution](active/private-pr-source-attribution/README.md) | Active; originating identity slice | #6068 |
| [Remote Picker Seed Parity](active/remote-picker-seed-parity/README.md) | Active | #6057 |
| [Worktree Conclusion Tidier](active/worktree-conclusion-tidier/README.md) | Draft; audit capability released/installed, live pilot gated | #6060 |
| [Native Context Handoff Compatibility](active/native-context-handoff-compatibility/README.md) | Active; capability-contract investigation | #6028 |
| [Linux Role Fleet](active/linux-role-fleet/README.md) | Active; reviewed Komodo-first plan and isolated adoption proof | #6030, #5861 |
| [Gateway and SSH Fleet Onboarding](active/gateway-ssh-fleet-onboarding/README.md) | Active; bounded artifact-assembly source qualified and merged, proof/publication and ordered setup/adoption remain open | #6681 / #5861; closing source responsibility returns to tracked integration backlog |
| [Durable PR-Watch Delegation](active/durable-pr-watch-delegation/README.md) | Active; first-class PR service/fleet plan reviewed; runtime, owner and dispatch gates retained | #6007, #6286, #7188 |
| [Versioned Singleton Manager](active/versioned-singleton-manager/README.md) | Active | #5655 |
| [Status-monitor singleton correctness](active/status-monitor-singleton-correctness/README.md) | Draft; planning only, cold-start prerequisite satisfied | #5512 (restart), then #5453 (replacement and promotion/cutover) |
| [Adopter Material Refresh](active/adopter-material-refresh/README.md) | Active; primary documentation slice complete, preview/reference work unassigned | #5799 |
| [Machine Fleet Routing Foundation](active/machine-fleet-routing-foundation/README.md) | Active; contract implementation | #5789 |
| [Immutable Dev Slot](active/immutable-dev-slot/README.md) | Active; supersedes mutable/editable deployment; full admission/adopter and bidirectional-cutover acceptance retained | #5472; merged Dev deployment stays #7028/#7029 |
| [Machine Transport Convergence](active/machine-transport-convergence/README.md) | Active | #5737, #5738, #5740, #5741, #5972, #5973, #5974, #6039 |
| [agent-index Standalone Service](active/agent-index-standalone-service/README.md) | Active; fleet integration reviewed, container image slice | #5768, #5769, #6383 |
| [agent-dispatch Standalone + Container](active/agent-dispatch-standalone-container/README.md) | Active; Phase 1 landed | #6177 |
| [Dispatch Task Lifecycle and Conversations](active/agent-dispatch-monitor-and-confirmed-state/README.md) | Active; submission/output/delivery amendment proposed | #3681 |
| [Dispatch Tasks-Pane UX](active/agent-dispatch-tasks-pane-ux-overhaul/README.md) | Active; review/history/follow-up amendment proposed | #3681 (backend dependency) |
| [Lean Session Lifecycle](active/lean-session-lifecycle/README.md) | Draft | #5579, #5664, #2619 |
| [Session Intelligence and Accounting](active/session-intelligence-and-accounting/README.md) | Active | #5665 |
| [Operator Attention Contract ("what needs you")](active/operator-attention-contract/README.md) | Active (Phases 1-3 built; `bridge` + `pr` sources in review) | #5668 (core + `dispatch`, merged), #5813 (`bridge` + `pr` with their sibling commands); clients separately |
| [Supervised-Lane Process Discipline](active/supervised-lane-process-discipline/README.md) | Draft | #5301 |
| [Worker-Status Observability Hooks](active/worker-status-observability-hooks/README.md) | Draft | #5257 |
| [Compatibility-Root Decoupling](active/compatibility-root-decoupling/README.md) | Active; completed helper slices landed, remaining migration/census and full acceptance open | #5293 |
| [Retire Dead-Letter Status](active/retire-dead-letter-status/README.md) | Draft | #4744 |
| [ai-attribution Audience-Based Disclosure Policy](active/ai-attribution-audience-policy/README.md) | Active (Phase 1 done) | #2965 |
| [agent-dispatch Recipe Composability](active/agent-dispatch-recipe-composability/README.md) | Active | #4959 |
| [Configurable token-command sourcing](active/token-command-sourcing/README.md) | Draft | _pending_ |
| [CI Identifier Leak Guard](active/ci-identifier-leak-guard/README.md) | Active | #3923 |
| [CI Reliability & Flakiness Telemetry](active/ci-flakiness-telemetry-and-reliability/README.md) | Active | _pending_ |
| [Worktree/Effort Railroad Binding](active/worktree-effort-railroad-binding/README.md) | Draft | #3581 |
| [Worktree Head-Succession Hardening](active/worktree-head-succession-hardening/README.md) | Draft | #3584 |
| [Picker Creature Comforts](active/picker-creature-comforts/README.md) | Draft | #3586 |
| [Dev/Main Release Pipeline](active/dev-branch-release-pipeline/README.md) | Active (Phases 7 and 9); first contributor-regression cohort released: 322 units, natural 12m12s cycle | #3336 |
| [Promotion-Failure Reactive Fix Agent](active/promotion-failure-reactive-fix-agent/README.md) | Active | _TBD_ |
| [Full-Harness Startup Reliability](active/full-harness-startup-reliability/README.md) | Active | #3303 |
| [Unified Skill Review](active/unified-skill-review/README.md) | Draft | #2847 |
| [Handoff Cutover Lifecycle Journal](active/handoff-cutover-lifecycle-journal/README.md) | Blocked; parked by maintainer direction, source slices credited and complete acceptance retained | Explicit resumption required; existing Plan/Validation, issue owners and claims unchanged; #2457 remains source provenance |
| [Context-Handoff Overhaul](active/context-handoff-overhaul/README.md) | Active; complete retained acceptance, implementation/native gates open | Plan/Validation/Journal and open bounded-source issues; #2594 is source provenance after reviewed complete intake |
| [Custom Context Aggregator Retirement](active/custom-context-aggregator-retirement/README.md) | Draft | #2173 |
| [agent-logger Aggregate Configuration](active/agent-logger-aggregate-configuration/README.md) | Active; complete aggregate authorization and adoption acceptance retained | Plan/Validation/Journal plus open bounded source issues; #1817 is historical after complete reviewed intake |
| [Balanced Profile Assignment](active/balanced-profile-assignment/README.md) | Active; implementation merged, deployment acceptance unverified; default-off semantics retained | #1564; usage/deprecation decision remains #4871 |
| [Budget-Aware Model Routing](active/budget-aware-model-routing/README.md) | Active; budget product superseded by #16810, independent routing work unchanged | Prior evidence, deferrals and bounded source issues; historical #2137 |
| [Evidence-Calibrated Model Routing](active/evidence-calibrated-model-routing/README.md) | Active | Plan/Validation/Journal plus open bounded source issues; historical #2014 after reviewed intake |
| [agent-bridge Contract Evolution](active/agent-bridge-contract-evolution/README.md) | Draft | #1460 |
| [agent-bridge AHP Convergence](active/agent-bridge-ahp-convergence/README.md) | Draft | #1266, #1308 |
| [agent-bridge Delegation Convergence](active/agent-bridge-delegation-convergence/README.md) | Active | #1448 original; reviewed Plan/Validation/Journal with independent source claims and assigned #1266 preserved |
| [agent-bridge Session Discovery](active/agent-bridge-session-discovery/README.md) | Draft | #2530 |
| [agent-bridge CLI-Mode Sessions](active/agent-bridge-cli-mode-sessions/README.md) | Active | See effort |
| [Proposed Alignment/Convergence of Observable agent-bridge CLI Sessions](active/agent-bridge-cli-session-alignment/README.md) | Active | See effort |
| [CLI-Default Bridging](active/cli-default-bridging/README.md) | Active; Phase 6 research complete, SDK prompt fix merged to dev, arbitration next | #6647, #5930 |
| [Migration Intake](active/migration-intake/README.md) | Draft | See effort |
| [Account-Aware Operations](active/account-aware-operations/README.md) | Draft | See effort |
| [Agent Machines Declarative Control Plane](active/agent-machines-declarative-control-plane/README.md) | Active | #1418 historical; retained reset/prelaunch use reviewed Plan/Validation/Journal and open per-slice claims |
| [Review Automation Reliability](active/review-automation-reliability/README.md) | Blocked; parked by maintainer direction, delivered slices retained | Explicit resumption required; #2423 and existing phase/ground/native owners retain complete acceptance |
| [Marketplace-Scoped Installations](active/marketplace-scoped-installations/README.md) | Blocked; parked by maintainer direction, source slices credited and complete acceptance retained | #1096 stays open; explicit resumption required, existing owners/claims and clean-room-only activation boundary unchanged |
| [Native-Construct Convergence](active/native-construct-convergence/README.md) | Active | #985 |
| [Governed Python Artifact Promotion](active/governed-python-artifact-promotion/README.md) | Active | #4876 |
| [Progressive Context Disclosure](active/progressive-context-disclosure/README.md) | Active | #1612 original; reviewed Plan/Validation/Journal, unchanged lanes and open bounded-source claims |
| [Restricted Venue Targets](active/restricted-venue-targets/README.md) | Draft | #1188 |
| [Test Portfolio Rationalization](active/test-portfolio-rationalization/README.md) | Active | #1303 |
| [Terminal Worktree Reclamation](active/terminal-worktree-reclamation/README.md) | Draft | #1488 |
| [Venue Parity](active/venue-parity/README.md) | Active | #954 |
| [Windows Launch Hardening](active/windows-launch-hardening/README.md) | Active | #786 |
| [Worktree Manager Control Plane](active/worktree-manager-control-plane/README.md) | Active | #352 |
| [agent-index Engine Daemon](active/agent-index-engine-daemon/README.md) | Active | See effort |
| [Vendored Installer Engine](active/vendored-installer-engine/README.md) | Active | See effort |
| [Module Componentization Discipline](active/module-componentization-discipline/README.md) | Active | #2805 |
| [Componentization Campaign Auto-Worker](active/componentization-campaign-auto-worker/README.md) | Draft | #3372 |
| [Authoritative Write-Through Daemon](active/agent-worktrees-authoritative-daemon/README.md) | Active | #3761 |
| [Mux Companion Manual Cutover Diagnostics](active/mux-companion-manual-cutover-diagnostics/README.md) | Active; live Sidecar plan #9960 merged, tested timeline/owner-observation foundation awaiting source review; attached feeds and original manual/head/Relay gates remain open | #8811 Sidecar continuation; #4369 historical source |
| [Coverage-Guided CI Test Selection](active/coverage-guided-ci/README.md) | Draft; proposed Windows PR waves, complete native qualification remains open | #4453 |
| [Per-Worktree Activity State](active/per-worktree-activity-state/README.md) | Active | #5664 |
| [Persistent Installer Diagnostics](active/persistent-installer-diagnostics/README.md) | Active; reviewed contract merged, native logging implementation admitted | #8370; independent diagnostics delivery, separately qualified #6859 continuation |
| [Update Flow Observability](active/update-flow-observability/README.md) | Active; reviewed audit, accurate outcomes and machine-result framing next | #6812; #6826, #6827; existing installer repair owners retained |
| [Native Target Preference Authority](active/native-target-preference-authority/README.md) | Active; proposal merged, native adapters and Windows/Linux execution proof before inheritance remain open | #5708; preserves #7069/#6987/#5839/#7057 owners |


## Completed effort index

| Effort | Outcome | Coordination |
|--------|---------|--------------|
| [Session quota only](2026/12/18%20session-quota-only/README.md) | Monthly quota on demand; budget runtime and startup guidance retired on dev. | #16810, #16811, #16815 |
| [Reach-first guidance](2026/12/17%20reach-first-guidance/README.md) | Audited session copies and applied task-first guidance and current Copilot formats to customization authoring. | #16745, #16747, #16752 |
| [Compact plugin discovery](2026/12/17%20compact-plugin-discovery/README.md) | All 25 plugins advertise a command or skill; rule sources reduced by 61%. | #16730, #16731, #16733 |
| [Architecture, Vision, and CLI-Surface Simplification](2026/12/13%20architecture-and-cli-simplification/README.md) | Done; Phases 1–4 (`#16262`–`#16351`) promoted to `main` (`#16358`), 19 KillSwitch GUIDs (`1.02 ms` revert), `PATH`-first `[CLI-RELEARN]`, `libs/cli-core`, and 5 orchestration drills qualified across Windows and Linux | #16260; preserves #7028 (`source-managed-runtime-installs`) and #7947 (`reconstructible-runtime-state`) |
| [Conflict-Free Submissions](2026/12/13%20conflict-free-submissions/README.md) | Done; derived unit packet, retired same-PR hash pins, contribution rule and weekly conflict-hotspot report merged | #15653; Phase 6 measurement in #15725 |
| [Vault Cache Observation](2026/12/13%20vault-cache-observation/README.md) | Done; implementation released and isolated Windows observation packet qualified | #14983; preserves #12900 maintenance and existing protection/lifecycle owners; no production rollout or consumer acceptance |
| [Devcontainer Test Isolation](2026/12/13%20devcontainer-test-isolation/README.md) | Done | #5040 |
| [Agent-Process Self-Report Registry](2026/12/12%20agent-process-self-report-registry/README.md) | Draft | #5559 |
| [Handoff Live Cutover](2026/12/12%20handoff-live-cutover/README.md) | Active | #2249† |
| [Handoff Cutover Reload Robustness](2026/12/12%20handoff-cutover-reload-robustness/README.md) | Active | #5250† |
| [SessionStart Static/Dynamic Content Conformance](2026/12/12%20sessionstart-static-dynamic-conformance/README.md) | Active | #2256 |
| [Tiered Payload Provisioning](2026/12/12%20tiered-payload-provisioning/README.md) | Draft | See effort |
| [agent-dispatch Worker Operating Procedures](2026/12/12%20agent-dispatch-worker-operating-procedures/README.md) | Done | #3897 |
| [Launch-Time Model/Effort/Context Preference Flags](2026/12/12%20launch-time-model-preference-flags/README.md) | Done | #4776 |
| [Picker New-Session Prompt + Registered-Pivot Composer](2026/12/12%20picker-new-session-prompt-and-composer/README.md) | Done | See effort |
| [Backlog Reconciliation](2026/12/04%20backlog-reconciliation/README.md) | Done for current cleanup; final complete 639 OPEN, 90 below fixed 729, three new verified source completions | #7556; accepted owned historical continuation #15448 retains 36 leads and wider proof obligations; no historical fulfillment, source/copy/resource release or rollout |
| [Discoverable PR Ownership](2026/12/03%20discoverable-pr-ownership/README.md) | Done for bounded discovery scope; reviewed implementation released as Worktrees 1.30.74-dev1, three native Windows packaged cases passed | #12957 retains backfill, repair, settlement, routing and broader qualification; existing owners preserved; no production rollout or live-agent proof |
| [Host-Protected Execution Admission](<2026/11/24 host-protected-execution-admission/README.md>) | Done for finite proposal scope; concrete contract #14442 merged after exact-head approval and required CI | #14006 remains open for separately assigned implementation and qualification; preserves #9709/#13204 owners; no implemented support or rollout |
| [SSH-First Terminal Launch](<2026/11/23 ssh-first-terminal-launch/README.md>) | Done; reviewed launch and admission-race repairs released, affected Windows/Linux runtimes live-verified | #14047 owns archive/issue/worktree closeout; #10377 retains the independent full-update gap; #6057/#8375 keep broader parity/audit ownership |
| [Legacy Bytecode Reclamation](<2026/11/21 legacy-bytecode-reclamation/README.md>) | Done; #13865 merged after current-head review, required CI and native Windows/Linux qualification | #12886; source archive only, parent tracks and installed-observation gates remain open; no real cleanup or rollout |
| [Bridge Pending Queue Controls](2026/11/20%20bridge-pending-queue-controls/README.md) | Done; released queue controls and actual Bridge-facing runtime/read-only inspection qualified | #13734/#13770 broader native receiving acceptance remains; separate #10377/P13617 full-update gate stays open; no production queue effects |
| [Windows Machine-Protected Cache](2026/11/20%20windows-machine-cache/README.md) | Done; reviewed implementation #13022 reached Main in Vault 0.1.313-dev1 | #13009; native source qualification recorded; adopter deployment, migration and credential custody remain separate |
| [Cancelled Handoff Obligations](2026/11/20%20cancelled-handoff-obligations/README.md) | Done for finite source scope; #13644 merged,242 contained controls plus final parser/transfer proof and strict40-file original-profile CI qualify | Only #4619 OS3-OS4/OSV2 accepted across five original/refined rows; original discussion reservation complete, parent Open and all other custodians retained; no rollout |
| [Verified Owner Projection](2026/11/20%20verified-owner-projection/README.md) | Done; #13586 merged,159 exact-source Windows cases and strict three-file Linux/Windows CI qualify | Only #4619 OA1-OA3/OAV1-OAV3 accepted; original discussion reservation complete, parent Open and all other custodians retained; no rollout |
| [Registry Local-Only Sync](2026/11/20%20registry-local-only-sync/README.md) | Done; reviewed local-only skip source merged,149 exact-source Windows cases and strict four-file CI qualify | #4173 A5 / historical #4228 only; finite original reservation complete, whole project-context parent Open; no rollout |
| [Configured Worktree Base Preparation](2026/11/17%20worktree-base-preparation/README.md) | Done for finite source scope; #13033 merged after clean final-head review, required CI and 195-case exact-source qualification | #13013 closed and original claim completed; preserves #4093 fallback, #4303 resume, contributor/workspace custody and #3336 promotion; no rollout |
| [Verified User-Output Delivery](2026/11/17%20verified-user-output-delivery/README.md) | Done for source scope; #13071 merged after current-head approval, required CI and native Windows/Linux qualification | #13040 closed; normal promotion stays #3336 and broader lifecycle/adoption stays #10968; no real user-storage operation or rollout |
| [Reliable Git and Daemon Environments](2026/11/17%20reliable-git-environments/README.md) | Done for finite source scope; #12974 merged after exact-head approval, required CI and Linux/Windows native qualification | #12939 retains archive and final native worktree/claim settlement; #12433/#10212 keep mapping ownership and #3336 keeps promotion; no rollout |
| [Python Bytecode Cache Lifecycle](<2026/11/14 python-bytecode-cache-lifecycle/README.md>) | Done; shared user-cache policy, indexed retirement, consumer migration and bounded legacy update relief merged; complete Main release #12613 verified | #10968 retains real-host adoption, 24-hour observation and unrelated tracks; #12609/#12013 retain native Manager qualification; no real-cache deletion or rollout |
| [Standing Pairing and Lifetime](2026/11/12%20standing-pairing-lifetime/README.md) | Done for source scope; implementation #12213 merged after clean review, required CI, canonical 403-case capture and complete Linux/macOS/Windows native qualification | #12171 retains archive and exact source-worktree settlement; existing custody and finite pools preserved; no live enrollment or rollout |
| [Dispatch Slot Service Launchers](2026/11/12%20dispatch-slot-service-launchers/README.md) | Done for source scope; implementation #12217 reviewed and merged, actual Main release #12265 verified as Dispatch 0.19.18-dev1 | #11875; preserves contributor-owned #11960 reader correction and native hold, #10847 retirement and #10377 upgrade owners; no host repair or rollout |
| [Topology Dispatcher Integration](2026/11/11%20topology-dispatcher-integration/README.md) | Done for source scope; all six phases merged through #12139 with isolated native recovery and reserve-preserving admission evidence | #12009; Worktrees, Bridge and Dispatch custody retained; no live adoption, materialization or rollout |
| [Dispatch Standing Charters](2026/11/10%20dispatch-standing-charters/README.md) | Done for source scope; plan #11882 and implementation #11962 merged after approval and required CI, implementation promoted through #12001; adoption prerequisites documented | #11770; existing registrar, lifecycle, materialization and topology owners retained; no enrollment, materialization or rollout |
| [CWD-Owned Command Context](2026/11/10%20cwd-owned-command-context/README.md) | Done for requested source-and-audit scope; owner-reference removal merged in #11895, 595 inputs/declarations classified and implementation worktree finalized | #11883; 143 migration candidates remain individually tracked in #11891/#11892/#11893; no rollout |
| [Portable Agent Topology](2026/11/09%20portable-agent-topology/README.md) | Done for source scope; portable dispatcher, schema and read-only helper merged in #11738 after approval and required CI | #11715 retains archive and native settlement; normal promotion and authorized live adoption remain separate, no rollout |
| [Mux Question Answers](2026/11/09%20mux-question-answers/README.md) | Done; reviewed source released, both authorized installed environments accepted a fresh mux answer and same-conversation continuation | #11371 retains archive review/Main publication and exact resource settlement; #10486 keeps broader MCP handover/whole-suite acceptance |
| [Mux Functional Continuity](2026/11/09%20mux-functional-continuity/README.md) | Done for source scope; plan #11547 and implementation #11564 merged, exact-source PSMux 3.3.8/3.4.0 native consumers passed | #11544; normal promotion and separately authorized installed adoption remain independent; no host rollout |
| [Durable Goals and Steers](2026/11/07%20durable-goals-and-steers/README.md) | Done for source scope; reviewed plan and implementation #11408/#11432 merged, actual native replay qualified | #11403; normal promotion and authorized installed adoption remain separate; semantic reading not asserted |
| [Worktree Activity Convergence](2026/11/07%20worktree-activity-convergence/README.md) | Done for the four requested fixes; source released, selected installed code/resident and fresh native Picker controls accepted | #11195 closeout; #6389/#11322/#10752 retain independent installer convergence, original retirement/publication/event owners preserved |
| [Live Question Answers](2026/11/07%20live-question-answers/README.md) | Done for source scope; authenticated exact-request answers merged in #11309 after approval, required CI, native structured-form proof and 285-case contract qualification | #4418 retains native legacy input qualification; #6917 MR9/MRV10 receives the Windows capture investigation from retired #11311; no shared-session answers or rollout |
| [Windows Qualification Escape Hatch](2026/11/07%20windows-qualification-escape-hatch/README.md) | Done; released owner-only hosted flow, all 68 focused Windows tests, actual concurrent fixed-ref transport, retained-source reuse and truthful failure/incomplete results accepted | #11169; #10765 retains the named-packet request and source-workspace retirement; no shared rollout |
| [Effort Readback Economy](2026/11/06%20effort-readback-economy/README.md) | Done; effort digest helper and targeted-readback guidance merged in #11149 after review and required CI | #11143; README restructuring continues in #11148; no rollout |
| [Repository Write Guidance](2026/11/06%20repository-write-guidance/README.md) | Done; native write guidance reviewed, released and installed as Worktrees 1.24.493-dev1; all five actual native controls and owned fixture cleanup passed | #10778 retains immediate archive, native focus/worktree/claim and issue settlement; broader latency qualification stays #7935; no fleet rollout |
| [Copilot Driver Core Vision](2026/11/05%20copilot-driver-core-vision/README.md) | Done; coherent core-app, broker, caller and lifetime vision merged in #10768 after approval and required CI | #10765 retains implementation and acceptance; existing component owners retained, no extraction or rollout |
| [Embody Session State](2026/11/05%20embody-session-state/README.md) | Done for source scope; truthful native-state receipts and optional bounded observation merged in #10749 after review and required CI | #10745 retains archive, focus/worktree and issue settlement; normal promotion #3336 and authorized adoption separate, no rollout |
| [Compatible Packages and Session Resume](2026/11/05%20compatible-packages-and-session-resume/README.md) | Done for source scope; package admission and resume defaults merged in #10673 | #10657; normal release #3336 and authorized adoption separate; no rollout or live shutdown |
| [Managed Session Activation](2026/11/05%20managed-session-activation/README.md) | Done for source scope; passive admission, scoped positive reuse and automatic consumer gates merged in #10589 after review and required CI | #10564 retains archival-PR, issue, source-worktree and agenda settlement; normal promotion and authorized adoption separate, no installed rollout |
| [Responsive Codespace Admission](2026/11/05%20responsive-codespace-admission/README.md) | Done for source scope; responsive provider operations, cancellation/restart custody and terminal cleanup merged in #10622 after approval and required CI | #10601; normal promotion #3336 and installed acceptance separate; next source objective #10636, no live effects or rollout |
| [Relay Token Store Concurrency](2026/11/04%20relay-token-store-concurrency/README.md) | Done for source scope; OS-held transactions, strict reads and responsive authorization merged in #10597 after approval and green CI | #10591; promotion and installed acceptance separate; next source objective #10601, no live credentials or rollout |
| [PR Attention Setup](2026/11/03%20pr-attention-setup/README.md) | Done for delivered guidance-only source in #10217; dated archive and post-effort settlement governed by #10205 | #10205 retains archive-PR, issue/binding and owned-worktree settlement; no activation or rollout |
| [Vault Configuration Activation](2026/11/03%20vault-configuration-activation/README.md) | Done; strict configuration opt-in merged in #10124, Linux/Windows native qualification passed, released as Vault 0.1.190-dev1 | Bounded #2350 Vault adopter only; existing installer owners retained; no installed rollout |
| [Context-Qualified Agenda Continuations](2026/11/01%20context-qualified-agenda-continuations/README.md) | Done; explicit queue/stack and context-qualified source, complete raw-input policy and enum/prose/Markdown field contract merged in #9902 after review and required CI | #9897 retains immediate archive/issue/ownership settlement; normal promotion #3336 and authorized adoption separate; #8811 broader custody retained; no rollout |
| [Agenda CLI and Live Updates](2026/11/01%20agenda-cli-live-updates/README.md) | Done; standalone transactional commands, bounded held resident delivery and connected consumer merged in #9869 after review and required CI | #9855; normal promotion #3336 and authorized adoption separate; #8811 broader custody retained; no rollout |
| [Agent Configuration Reference](2026/11/01%20agent-configuration-reference/README.md) | Done; all fourteen owner references, four-tier consumers and downstream examples published after review and required CI | #9776/#9801/#9823; preserves #2350/#4205 broader ownership and external contributor work, no rollout |
| [Deferred Agenda Continuation](2026/10/31%20deferred-agenda-continuation/README.md) | Done; reversible deferred branches, bounded due/response inspection and decision-ready preparation merged with approval and required CI in #9786 | #9777; promotion remains #3336, installed rollout separately authorized; no polling daemon or effect execution |
| [Durable Scope Authorization](2026/10/30%20durable-scope-authorization/README.md) | Done; charter-bounded useful autonomy, optional Scope Approvals and checkpoint/handoff carriers merged with approval and required CI in #9741 | #9736; promotion remains #3336, installed rollout adopter-owned; oversized-skill follow-up #9742 |
| [Knowledge Projection Preparation](2026/10/30%20knowledge-projection-preparation/README.md) | Done; companion ignore preparation, shared-exclude serialization and complete namespace coverage merged with approval and required CI in #9721 | #9712; normal promotion remains #3336, main publication unconfirmed, no installed rollout |
| [Configurable AI Attribution](2026/10/30%20configurable-ai-attribution/README.md) | Done; canonical profile/guidance/pure decorator merged and released as 0.1.5-dev1, selected adopter fork retired through reviewed configuration | #9633/#9637/#9646; #2965/#9627 custody retained; activation remains adopter-owned, no rollout |
| [Client Request Interpretation](2026/10/30%20client-request-interpretation/README.md) | Done; current-preference snapshots, 300-second timeout and bounded local interpretation merged in #9632 and released in #9652 | #9609; exact memory/builtin origins remain explicitly unknown without provenance; no installed rollout |
| [Launch Boundary Repairs](2026/10/30%20launch-boundary-repairs/README.md) | Done for source scope; five repair PRs merged, four repair-only worktrees finalized, coordinator retained until archive publication | #9520; #8051 relay budgets, #5761 discovery, #5512 monitor and #9322 PATH retained; no rollout or live venue retry |
| [Local Request Capture](2026/10/29%20local-request-capture/README.md) | Done; portable operator-owned raw capture merged in #9589, synthetic transport and actual native Windows CLI qualified | #9581; normal promotion #3336, no shared-service logging or installed rollout |
| [Effort Agenda Companion](2026/10/28%20effort-agenda-companion/README.md) | Done; worktree-journal-local guidance and read-only next/check helper merged in #9421/#9429, paired spike and manual/Windows/Linux qualification recorded | #9377; normal promotion remains #3336, no installed rollout; #3581/#3582/#3583 ownership retained |
| [Direct Instruction Propagation](2026/10/27%20direct-instruction-propagation/README.md) | Done; direct-copy publisher, reader and independent compatibility source merged in #9336/#9350, qualified without runtime instruction attestation | #9329; #9097 owner retained; normal promotion and separately authorized rollout |
| [Machine Alias Compatibility and Locality](2026/10/26%20machine-alias-compatibility-and-locality/README.md) | Done; qualified and authorized native/guest installation, ordinary tuple acceptance, all 362 native records/current rosters and actual direct-login/SSH agent readiness verified; exact validation resources retired | #5674 · #6945 · #7057; reviewed #7097 integrity intake remains with authoritative-daemon; original source/resources and wider transport owners preserved |
| [Repository PR Fleet Sweep](2026/10/25%20repository-pr-fleet-sweep/README.md) | Done; complete one-shot census, selected original-root observations and bounded publication repair merged in #8855 with approval, required CI and native Windows/Linux proof | #8802; source-only delivery, no runtime rollout; broader #7039 ownership retained |
| [Native Mux Launch Contract](2026/10/23%20native-mux-launch-contract/README.md) | Done for bounded source delivery; terminal custody, connected status and selected-directory repairs merged in #8031 | #7962 retains human/native qualification, release and authorized rollout; no installed changes |
| [Generation-Bound Guidance](2026/10/23%20generation-bound-guidance/README.md) | Done for bounded source delivery; generation reuse, protected partial publication and late notices merged in #8045 | #7943 retains full native entry, cold-bootstrap, release and installed acceptance; no rollout |
| [Telemetry Measurement Contract](2026/10/22%20telemetry-measurement-contract/README.md) | Done; QoS/Engagement contract, 58-entry catalog and future instrumentation plan merged; no runtime adoption | #8102; existing Performance Telemetry and production owners retain implementation/rollout |
| [Picker Pending Binding](2026/10/22%20picker-pending-binding/README.md) | Done for the admitted source increments; consumer and config-dir producer merged, two scalar queries retained | #7938 remains open for full cold/native, remote, release and installed acceptance |
| [Dynamic Reverse Reservations](2026/10/22%20dynamic-reverse-reservations/README.md) | Done; bounded coordinator/finite-forward composition and isolated SSH consumers merged; no rollout | #7719; remaining production integration explicitly transferred to #7238, source custodians retained |
| [CodeSpaces Authentication CTA](2026/10/22%20codespaces-authentication-cta/README.md) | Done; reviewed provider/Manager source merged, no native authorization or rollout | #7793 retains native acceptance and rollout; #4180 remains separate |
| [RedirectionGuard Adoption](2026/10/20%20redirectionguard-adoption/README.md) | Done; shared interpreter and failed-front-door source repairs merged to Dev and qualified; no rollout | #7445; publication and installed-consumer recovery retained by #7305, construction by #7420 |
| [Gateway Native Qualification](2026/10/20%20gateway-native-qualification/README.md) | Done; explicit native selection and actual exact-source amd64/ARM64 assembled proofs merged, private evidence/images retained; no rollout | #7257 retains provider/live-edge gates; authentication, lifecycle and adoption owners unchanged |
| [ADO PR Stewardship](2026/10/20%20ado-pr-stewardship/README.md) | Done; central ADO evidence/configuration/owner integration released, installed worker policy proved, consumer tool forks retired | #7203; separate #3336/#6007/#7051 obligations retained |
| [Gateway Role Tunnels](2026/10/19%20gateway-role-tunnels/README.md) | Done; reusable runtime/image and generic ingress merged, native amd64 isolated proof and readiness record; no rollout | #7257 retains native ARM64/live edge/provider gates; broader #6236/#6030 remain open |
| [Remote ACP Provider Contributions](2026/10/20%20remote-acp-provider-contributions/README.md) | Done; generic target/scoped-auth source merged to dev, pending release; no rollout | #7218; host/adopter acceptance #7237, release #3336 |
| [Maintenance-Safe Module Opt-In](2026/10/19%20maintenance-safe-module-optin/README.md) | Done; strict default-off consent and bounded native fixtures merged to dev, pending release; no rollout | #7213; residual reliability #7247 |
| [Remote ACP Client Transport](2026/10/16%20remote-acp-client-transport/README.md) | Done; runtime merged to dev, pending release, no rollout | #6908; runtime #6997 |
| [Bridge Workspace Owner Boundary](2026/10/16%20bridge-workspace-owner-boundary/README.md) | Done; released owner-process repair and preserved managed-session resume verified | #6757; #6776 |
| [Workspace Acquisition Continuity](2026/10/13%20workspace-acquisition-continuity/README.md) | Done; runtime merged to dev, main publication unconfirmed, no host rollout | #6440; automatic promotion remains #3336 |
| [agent-bridge Attention Waits](2026/09/03%20agent-bridge-attention-waits/README.md) | Done; archived | #1450 |
| [Plugin Process Hygiene](2026/09/13%20plugin-process-hygiene/README.md) | Done; archived | #736 |
| [agent-dispatch Workers Configuration Section](2026/10/12%20agent-dispatch-workers-config-section/README.md) | Done; local controls and native override proof landed | #6282; remote UI/validation transferred to #6283 |
| [PR Recovery Break Glass](2026/10/12%20pr-recovery-break-glass/README.md) | Done; released recovery demonstrated | #5817 |
| [Mux Child Window Suppression](2026/10/12%20mux-child-window-suppression/README.md) | Done; published repair, verified reachable rollout, remaining adopter verification transferred | #6040 |
| [Vision Backport Sweep](2026/10/09%20vision-backport-sweep/README.md) | Done; 35-vision source reconciliation, implementation owners retained | #5456 |
| [Mutable dev slot](2026/10/22%20mutable-dev-slot/README.md) | Done; mutable/editable premise abandoned, not portfolio delivered | [Immutable Dev Slot](active/immutable-dev-slot/README.md), #5472; direct merged Dev deployment #7028/#7029 |
| [Repository Agent Exposure Policy](2026/10/24%20repository-agent-exposure-policy/README.md) | Done; released intrinsic hosting enforcement and selected installed acceptance verified | #8332; source-only workflows and external Code Review preserved |

## Local conventions

### Grouping and archive layout

- Active efforts use the flat layout `efforts/active/<slug>/`.
- Completed efforts archive to `efforts/<YYYY>/MM/DD <slug>/`.
- `efforts/TEMPLATE.md` is the local starting template.

### Participants and coordination

The `Participants` seam may name operating-system agents, worktrees, branches,
or other execution venues. Record only generic, public-safe identities and how
the participant is reached. Multi-agent efforts must name the branch topology,
the PR owner, slice ownership, and handoff rule in `## Coordination`.

### Issues and sources

- GitHub issues in `ThomasMichon/copilot-extensions` are the discrete tracking
  and public coordination tokens. Claim the relevant issue before beginning a
  stretch.
- Efforts are carved from vision-to-reality deltas, existing GitHub issues, and
  resumable plans under `docs/plans/`.
- Same-repository issue references may use `#NNN`; references to other
  repositories must be fully qualified.

### Cross-repo placement and sequencing

This repository hosts efforts for subjects implemented primarily in
copilot-extensions. A downstream or private driver may maintain a linked
elaboration, but the public effort remains generic and canonical for upstream
implementation. The equivalent cross-repo sequencing rule in `AGENTS.md`
requires reviewed upstream intent to land before any unreviewed downstream
publication; only completion markers follow implementation.

### Section set

Use the canonical template section set without renaming. Extract substantial
phase designs or inventories into sibling documents and link them from the
effort README rather than allowing the shared coordination document to sprawl.
