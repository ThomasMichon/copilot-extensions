# Legacy first-use foreground receiving contract

[Canonical effort](README.md) |
[Operator selection](inception-transcript.md#legacy-first-use-foreground-mapping) |
[Lifetime amendment](update-service-lifetimes.md) |
[Execution owner](execution-driver.md)

**State:** Reviewed receiving contract; #14011 merged the opt-in Python-only
receiver after current-head approval and required CI. Whole-chain implementation
and qualification remain pending.
**Coordination:** #7758 under #7028; future caller/test migration preserves the
separately completed original #9026 qualification.

**Receiving implementation slice:** the source now contains an additive,
opt-in Python provisioning receiver with the revision-1 identity below and
explicit `python-provision-only` scope. Request-local admission commits its
owned `running` state atomically rather than exposing replayable pending work.
This is not native construction support or activation of legacy `-Wait`.
The delivery and validation items below retain their whole-chain meaning;
none is closed by this narrower source slice.

The final source passes 40 receiver, authority and self-wait controls on each of
Windows and Linux through the canonical contained runner at original limits.
Linux validation uses an immutable committed snapshot on native storage.
The [source merge record](journal/2026/11.25%20python-foreground-receiver-merged.md)
and [validation history](journal/2026/11.20%20first-use-foreground-contract.md)
retain the exact merge, earlier runs and unknown-cause failures. This proves the
bounded Python receiving/parser/store/process controls at that source, not
native foundation construction, installed-peer rollback, legacy `-Wait`
activation or accepted-service independence. Historical timeout causes remain
unknown and are not waived by later passes.

## Goal and scope

Map the current legacy fixed `provision -Wait` first-use route to the ordinary
foreground contract selected by the operator. Finite foundation construction
and provisioning follow the caller. Report interruption, uncertainty and
recovery honestly; an absent ordinary receipt never becomes successful
completion.

Explicit background execution and independently accepted service setup/start
remain separate lifetime contracts. Internal `Mode=launch/owner`, `ServiceMode`,
automatic/manual classification, a created PID and a running finite-bootstrap
record do not select background execution or establish service acceptance.

This specializes the parent's open P4bD and lifetime L1-L6 obligations. It is
not another installer, queue, bootstrap engine or completion objective. It does
not complete the Manager reference, selected-source footprint bootstrap, app
conversion or the parent's remaining installation and validation rows.

## Why the receiving contract comes first

The historical #9018 contract expected caller-independent accepted work and
the original ordinary receipt. The current lifetime amendment supersedes the
ordinary-background-worker-only model, without withdrawing historical credit.
Changing an unmerged caller/test to the selected foreground semantics therefore
requires an explicit prospective contract revision, not a weaker assertion.

The inspected first-use path has no execution-mode declaration. Its native
frontends detach finite first-use/foundation work, and its Python receiver
enqueues, starts a detached worker and observes. The launch acknowledgement is
explicitly non-durable; the ordinary receipt appears after enqueue, following
foundation construction. A finite foundation operation under execution-lock
custody is not an accepted Dispatch service-start operation.

The earlier caller-loss failure occurred after a birth-verified first-use owner
had exited, while its ordinary receipt log contained no complete receipt. That
parser outcome precedes DB/count/history checks; it does not prove a missing or
corrupt database. Returning `False` after terminal owner exit or dropping the
receipt/history invariant would hide the failure.

The then-current Dispatch job entered ordinary containment, not the canonical
native-lifetime admission owner. Its eligibility environment selector did not
grant escape. This plan neither clears containment nor changes caller Jobs to
make that diagnostic green.

Those observations describe the earlier source, not the current result of
#9026. The bounded cold-bootstrap receiver merged in #15500, followed by
#9026's complete original 24-cell native result and the scoped #15565 closeout.
That credit remains intact. Its independently owned cold lifetime does not
establish the separate ordinary foreground contract below.

## Receiving proposal (agent-recommended)

### One caller-owned finite chain

Use the existing native first-use frontends, canonical foundation production,
trusted request admission, `RequestSpec`/`Runner` construction and participant
installer path. Apply foreground ownership across the whole finite chain, not
only the final Python observer. Preserve headlessness, output/error propagation,
source and installation identity, and supported Windows/POSIX behavior.

The current request-local `run_explicit` primitive is a candidate building
block, not a sufficient implementation by itself. Enqueue commits `pending`
before the foreground drain starts it. Hard termination in that interval must
not leave foreground work eligible for later generic background execution.

The receiving owner must retain enough original operation and process custody
to report interruption or uncertainty and perform explicit, identity-bound
recovery. Reuse existing request/history and kernel-identity machinery; this
proposal does not prescribe a new mode column, queue or reconciliation service.
Never infer that no commit occurred from an empty stdout receipt. Preserve
original identities and uncertain effects rather than replaying a fresh request.

Lifetime must participate in compatibility/coalescing identity. Foreground
cancellation cannot confer ownership over a peer request, silently join a
background lifetime, drain unrelated pending work or terminate another owner.
Do not treat an interim busy outcome as installation success. The normal
explicit update path still owes bounded join/continuation or replacement
through its existing owner; stale records and old-runtime recovery cannot
permanently veto the incoming installation.

### Expand the receiver before migrating callers

Proposed semantic identity: `copilot-extensions.first-use-execution`, revision
`1`, with `foreground-finite-v1` support. This names required behavior, not an
implemented declaration or package-version requirement.

Advertise support through the owning selected foundation/runtime generation's
existing suitable immutable descriptor or operation-discovery seam, expanding
that seam provider-first where necessary. Resolve the generation that will
actually execute, not a newer payload or a mutable package stamp. Reuse a
generation's result; add no universal handshake or per-call discovery process.

The current `-Wait` frontend requests foreground semantics only after support
can be established. Keep CLI parsing strict. Preserve supported legacy callers'
documented baseline during expansion, with an explicit peer/deprecation and
provider-rollback window. An unversioned legacy baseline cannot establish the
new foreground guarantee merely by accepting an ignored field.

This choice does not select implicit background compatibility for the modern
`-Wait` route. If a selected peer cannot enforce foreground semantics, use an
explicitly equivalent supported path or report the actual contract gap before
effects. Keep the normal provider-first incoming upgrade path available without
requiring a healthy old runtime; do not turn incumbent provenance or cleanup
into an installation veto. Never effectfully probe new syntax and blindly
replay an older form.

### Keep accepted service work independently owned

Before service-owner acceptance, foreground cancellation stops finite work and
unaccepted candidates retain owned cleanup. At acceptance, the existing service
lifecycle owner retains startup/outcome, process-tree and immutable-runtime
custody. Cancelling its observer cannot kill accepted service work, roll it
back or authorize overlapping writes. Unaccepted remaining services do not
start after cancellation.

No background/service acceptance may be manufactured from the non-durable
launch acknowledgement, fixture preparation labels or a finite construction
record. Unsupported caller-Job/cgroup independence remains explicit. The
separate resident Python WMI proof is not qualification of this Python-free
finite path.

### Pre-interpreter receiving dependency (agent-recommended increment)

The current native fronts still launch an independent owner and wait as an
observer. Windows `Start-NativeFoundationProducer` also launches an independent
producer. The prepared `Invoke-NativeOwnedProcess` facade provides finite
caller-owned execution, but requires a selected Python helper. It therefore
cannot, by itself, own the preceding Python acquisition/construction phase.
The `copilot-daemon-native-bootstrap-v1` receiver delivered by #15500 admits a
bounded cold worker with independent instance custody; it must not be relabeled
as caller-owned or inferred from a successfully prepared handoff.

The next increment must establish the missing pre-interpreter capability before
changing a native consumer. Reuse the shared process and foundation owners:
no second installer, interpreter downloader, queue, native-code compilation or
general-purpose caller-identity override is introduced.

1. **Establish the provider contract.** Reconcile a bounded source assignment
   with the existing shared process/native owner through #7758 and #6234.
   The selected provider must retain the actual original caller and its cleanup
   boundary, own the finite construction tree before Python exists, and report
   genuine exit/settlement or uncertainty. Absence of the caller, a reused PID
   or an unavailable ownership observation is not permission to signal a
   candidate. Do not prescribe a new OS activation mechanism to fill an
   unsupported receiving boundary.
2. **Expand selected-generation discovery.** Advertise the actual
   pre-interpreter caller-owned semantics through that owner's passive,
   versioned descriptor. Before enrollment, interpreter acquisition/construction
   or other mutable installation work, require passive evidence for both the
   selected cold provider and the selected Python foreground receiver that will
   execute next. Extend the existing descriptor owner if it cannot represent
   both stages; do not discover a missing Python receiver only after building
   it. Bind both declarations to the actual selected immutable generations,
   not a newer payload. Recheck the constructed receiver against that admitted
   selection before publishing or changing the current foundation selector,
   not merely before handoff. On mismatch, leave the prior selector unchanged
   (or absent), refuse provisioning and service acceptance, and retain any
   construction effects with the original operation without replay. This
   recheck is not deferred initial discovery.
   Python-provision-only and independent native-bootstrap declarations alone
   are insufficient for the complete chain. Preserve old/new and rollback
   behavior; reject a required unsupported form before enrollment or mutable work.
   No package-version equality, effectful probe followed by replay, implicit
   background fallback or per-call discovery process is added.
3. **Connect one complete finite chain.** Only after provider support is
   established, compose native front, foundation producer, selected managed
   interpreter and the Python foreground receiver under the same caller-owned
   lifetime. Acquisition/configuration, toolchain selection, immutable inputs,
   staging/publication and service acceptance retain their existing owners.
   Do not inject a test interpreter, assume PATH Python, require a healthy old
   runtime or use a raw source footprint as a real install-source. Preserve the
   actual root's foundation/queue identities and exclude conflicting writes
   through bounded internal wait/join or replacement. Attempt identity-bound
   recovery as an optimization, not a prerequisite: if prior state is
   unrecoverable, preserve its outcome as unknown without replay and establish
   bounded fresh incoming execution in the same addressed root. Never rotate
   a root, fabricate receipt absence or admit parallel writers to avoid
   uncertain work.
4. **Migrate consumers separately.** Keep the completed #9026 original
   background/caller-loss contract and its evidence. A subsequent contribution
   may conditionally select the verified foreground form and add its caller/test
   expectations; it does not rewrite a merged qualification or treat it as
   superseded by Python-only receiving. Bridge and Vault remain part of the
   compatibility inventory. Service setup/start becomes independent only at
   its existing owner's actual acceptance boundary.

Provider review and coordination precede implementation of shared primitives.
If no existing provider can represent pre-interpreter caller custody, retain
this exact dependency and its owner rather than substituting WMI, breakaway,
a scheduler/service, helper-owned Python acquisition or weaker containment.
This proposal grants no such effects and transfers no source/resource custody.

Focused validation first uses pure or inert contained children at existing
budgets. Observe cancellation before admission, during managed-Python
acquisition/construction, after foundation publication, at queue commit/start
and during provisioning. Preserve original durable identities, receipt/history,
strict argument parsing, peer isolation and no replay after an uncertain exit.
Actual successful consumer flow, not a lifecycle flag, proves the full chain.
The compatibility matrix exercises missing, partial and incompatible providers,
old/new peers and rollback in both directions. Unsupported required chains
refuse before enrollment, interpreter construction or other installation
effects; assert that no service acceptance occurs. Do not send an unsupported
request through service-lifetime acceptance to satisfy another test.
Include a contained constructed-receiver mismatch after passive admission:
assert that the current selector remains unchanged or absent, provisioning and
service acceptance do not start, and construction effects retain their
original operation identity without replay.

A separate lifetime matrix uses only complete, passively admitted supported
chains. Exercise cancellation before service acceptance and after the service
owner's actual independent acceptance; accepted work remains independent while
unaccepted finite work retains caller custody.
Root/parent exit alone is not whole-tree settlement or proof about all caller
cleanup Jobs. Preserve existing lease, birth-pin, output, timeout and cleanup
owners; do not extend deadlines, clear containment or omit a negative control.
Real first-touch, installed-peer and native-lifetime evidence still requires
its separately admitted venue/packet. A contained pass is not deployment or
permission to rerun an earlier failed native request.

### Authoritative replacement assessment

This increment follows the installer's
[authoritative runtime replacement](../../../visions/installer/README.md#authoritative-runtime-replacement)
and does not exempt a legacy route from that target.

| Boundary | Required outcome and remaining acceptance |
|---|---|
| Incoming readiness and complete selection | Admit both selected receiving stages before installation effects, then prove the complete finite chain and actual ready/current selections. The broader required-app stage barrier remains the parent Goal's gate. Metadata or a plan merge is not readiness. |
| Incumbent recovery and manual continuation | Healthy old executables, old provenance and outgoing cleanup are not prerequisites for staging incoming inputs. The existing owner still owes bounded manual continuation through stale/unsupported state: exclude conflicting writes with bounded internal wait/join or replacement, attempt identity-bound recovery only as an optimization, preserve unrecoverable prior outcomes as unknown without replay, and establish fresh incoming execution in the same addressed root. No parallel writer, root rotation or permanent incumbent veto is permitted. This implementation/adoption work remains open. |
| Automatic/manual classification | Preserve the actual request's trigger and mode through construction and handoff. Automatic-only holds stay scoped to automatic work, not silently imposed on explicit manual requests. This plan enables no new automatic caller or scheduling. |
| State and sessions | Preserve configuration, authoritative data, durable outcomes, original operation identities, sessions and connectivity. Cancellation does not discard uncertain effects or authorize another writer. Actual state/consumer controls remain required. |
| Separate retirement | Only the existing central lifecycle/cleanup owner retires outgoing slots after its identity, live-reference and rollback checks. Incoming readiness does not wait on delayed retirement; the finite caller may settle only its own admitted tree. Accepted service work keeps its separate owner. No general deletion, process retirement or migration authority is added. |

Focused controls above score compatibility separately from supported lifetime
and service cases. Whole-chain native construction, bounded stale-state manual
continuation, installed rollback, first-touch, containing release and authorized
adoption remain open in this contract and the parent's P4bD/L1-L6 acceptance.

## Delivery plan (agent-recommended)

- [x] Review and merge this receiving contract and operator capture before
  runtime realization; #13605 preserves the complete parent Goal and original
  bounds. No technical validation is closed by that review.
- [x] Reconcile the finite receiving writer through #7758's existing execution
  coordination ([scope](https://github.com/ThomasMichon/copilot-extensions/issues/7758#issuecomment-7030981006)).
  Shared process/native and compiler-free changes retain the
  [leased-instance](../leased-daemon-instances/README.md) and
  [lean-runtime](../lean-runtime-dependencies/README.md) owners. A generic role
  table, closed tracking issue or absent PR search is not a custody transfer.
- [ ] Deliver receiving foreground support, including admission/start crash
  handling and truthful outcome/recovery, through existing owners. No healthy
  incumbent or second bootstrap engine becomes a prerequisite.
  #14011 delivers the Python-provisioning subset; native construction and the
  complete receiving chain remain open.
- [ ] Qualify the receiver through the actual finite first-use entrypoints,
  then migrate dependent native fronts and callers conditionally. Inventory
  Bridge and Vault runtime-gate consumers rather than assuming Dispatch is the
  sole consumer or deploying the suite in lockstep.
- [ ] Add and qualify a conditional foreground caller/test migration in a
  subsequent contribution, preserving #9026's completed original contract.
  Foreground finite work stops and its original outcome/recovery remains
  honest. Preserve real ordinary receipt/history/runtime-consumer checks;
  do not call a missing receipt a completed request.
- [ ] Record source/release and separately authorized adoption at their actual
  scope. Native-lifetime admission and the complete parent L1-L6/Plan/Validation
  gates remain open until their own outcomes are proved.

## Validation plan (agent-recommended)

- [ ] Through actual parsers/process seams, complete a foreground cold
  foundation and fixed provisioning operation without detaching finite work;
  retain ordinary receipt, exit/result, source, queue history and real consumer
  assertions.
- [ ] Exercise Ctrl+C, caller death and caller-owned tree/Job/cgroup cleanup
  before durable admission, during construction, after admission and during
  finite execution. Owned finite work stops; interruption/uncertainty is
  truthful and no unrelated owner is terminated.
- [ ] Kill in the enqueue-commit/start interval. A later generic drain cannot
  execute abandoned foreground work. Explicit recovery uses original custody
  and identities, preserves history and does not replay uncertain effects.
- [ ] Cover busy and compatible/incompatible coalescing paths: no peer draining,
  cross-lifetime joining or observer cancellation of another operation. Prove
  the normal explicit entry's bounded continuation/replacement path without a
  permanent stale-record or incumbent-recovery veto.
- [ ] Repeat before and after independently accepted service setup/start.
  Accepted work and retained runtime/process trees survive caller cleanup;
  bounded controls stop. Do not infer independence from a PID, immediate-parent
  exit or a blanket any-Job predicate.
- [ ] Cover new/new, supported old/new, new/old, missing/invalid declarations
  and supported provider rollback. No silent downgrade, ignored required
  semantics, unknown-argument tolerance or effectful probe/replay is permitted.
- [ ] Use existing bounded unit/contained consumer lanes and relevant clean-room
  first-touch coverage. Exercise actual supported Windows and POSIX contracts;
  name macOS or its concrete remaining limitation rather than treating Linux
  as proof for every POSIX platform.
- [ ] Select the existing canonical native-lifetime owner for any independence
  claim, including its disposable-host, private-scratch, lease, birth-pin and
  cleanup requirements. Extend an existing adapter only through its owner and
  reviewed contract; an eligibility flag or ordinary contained pass is not
  native admission. Existing operational holds and separate target approval
  remain binding.

## Completion boundary

A merged proposal or passing contained diagnostic does not implement this
contract, qualify service lifetime, release another owner's resources or
complete P4bD. This slice advances L1 while preserving the separately required
L2-L6, incoming readiness/complete selection, state/session preservation,
kill-by-default replacement, containing release and authorized adoption
obligations. No new paid venue, daemon, runtime rollout, WMI fallback,
containment relaxation or Job weakening is authorized here.
