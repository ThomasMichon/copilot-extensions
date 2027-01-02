# Simulation and application binding v1

[Proposal](README.md) | [Repository contract](contract.md) | [Acceptance cases](scenarios.md)

This is the behavior the [guidance](guidance.md) teaches agents to
specify and validate. It is not a runner bundled with the plugin.
Use an adopter's existing harness or a separately installed fixture.

## Portable transition

One request yields one response. These are **values**, not a requirement
to spawn a process or serialize every call. A profile can batch an entire
history in a warm runtime. A fresh runtime resumed from the same snapshot
must yield the same observations.

```json
{"contract":"queue/v2","now":10,"snapshot":{"revision":0,"free":1},"event":{"type":"reserve","key":"job:1","expected":0}}
```

```json
{"snapshot":{"revision":1,"free":0,"reservation":"job:1","owner":null},"reply":{"code":"reserved"},"effects":[{"port":"launch","key":"job:1","body":{"slot":1}}],"timers":[{"op":"set","id":"observe:1","at":3600010,"event":{"type":"observe","key":"job:1"}}]}
```

- `contract` selects one provided version before execution. `now` is
  nonnegative logical milliseconds. `snapshot` is null for initial state
  or the previous public value. `event` and `reply` are contract objects.
  `effects` and `timers` are ordered lists, empty when not used. Do not
  mutate inputs; object order is irrelevant, array order is not.
- Values are UTF-8 JSON with unique string keys, valid Unicode, booleans,
  null and exact integers in `[-9007199254740991, 9007199254740991]`.
  Reject fractions, duplicate keys and unknown envelope fields. Preserve
  absent versus null, text spelling, and zero versus false. Contracts
  define precise decimal or larger numeric values with explicit codecs.
- Reject unsupported versions, malformed envelopes and undeclared effects
  before commit. A domain refusal is an observed reply, not a runner error.
  Unless explicitly specified otherwise, it retains the snapshot and emits
  no effects or timers. The domain contract defines replay and conflict.

## Language profiles

The reviewed profile declares supported contract codecs, source file
types, entry invocation, deterministic built-ins, toolchain, static
admission, execution isolation and resource bounds. No package or vendored
dependencies, sibling imports, ambient files, network, environment, shell,
processes, real time, runtime randomness, native calls or dynamic loading
inside modules. Inject observations and entropy explicitly. The adapter,
not the candidate, selects dependencies for the **toolchain** and enforces
the same restrictions during compilation, initialization and tests.
No candidate-selected build hooks. A caught forbidden access still fails.

Start with a Python function and a JavaScript or TypeScript export behind
the same value contract. A compiled profile may build from source during
promotion. Its final binaries need their own behavioral checks; source
evidence alone cannot qualify a compiler, native binding or target.
Keep development test support out of the production interface.

## Event loop and effects

1. Seed an initial snapshot, explicit peer responses, ordered stimuli,
   clock, deterministic generator seed and limits. Order the queue by
   `(due, insertion_sequence)`. Assign a strictly increasing sequence on
   insertion. Generate alternate tie orders as separate histories.
2. Advance directly to the next due time, never sleep. Run one decision
   to completion. No synchronous callback into a transition. Reject
   timers in the past. Apply timer changes in order: `set` replaces the
   module-local ID with a fresh sequence; `cancel` takes just `op,id`
   and removes a pending timer if present. Neither revives a fired timer.
3. Compare and commit the expected revision, next state, consumed input,
   timer changes, receipt and ordered outgoing intents atomically. On a
   lost race publish none of the speculative results. Route the conflict
   to the owner for a fresh decision. Only after commit may a peer enqueue
   a response. Cycles across events are allowed, recursive calls are not.
4. On restart restore the queue, sequence counter, clock, timer generations,
   snapshots, inbox, outbox, delivery attempts and unresolved obligations.
   Branching a history copies these facts without sharing mutable state.
   Rebuilding a cache cannot lose acknowledged work or grant new attempts.
5. Stop on the declared horizon or quiescence. Report outstanding work
   and next deadlines; an empty queue with a required continuation missing
   fails. Bound events, consecutive same-time steps, output bytes, memory
   and real run time. An incomplete run cannot pass. Measure startup
   separately from steady-state cost per event.

Direct and queued delivery share `(source, destination, key)` across
attempts. The delivery peer owns deduplication, optional acceptance
receipts, debounce of explicitly coalescible refreshes and bounded backoff.
Same identity with changed content conflicts. After disconnect, rediscover
the intended peer and reconcile by key. Retry a proven non-send. If the
outcome is uncertain, retry with bounded backoff using the original key
and identical content when the peer guarantees one business effect across
concurrent duplicates, restart and the entire retry window. Preserve that
budget across restart. An inbox receipt alone does not establish this
guarantee. For non-idempotent operations or expired deduplication coverage,
observe rather than resend an uncertain write. An acceptance receipt does
not prove business completion. If a budget expires require an
observable continuation with subject, responsible owner, reason, next
action, future deadline and fallback. Reconcile or compensate across
domains, not through an assumed global transaction.

## Qualification

Before evaluation, freeze an independent campaign against stable behavior
IDs. Publish the obligations and development examples. Withhold control
generators, seeds, expected outcomes and unrestricted traces from agents
and candidates. A separate auditor sees public transitions and effects,
not private helpers. Static admission is a different check. A developer
test count is not a count of independent judgments.

Require a public observation at every declared checkpoint. Compare each
participant independently to the contract, not to its peers. Report
`match`, `mismatch`, `missing`, `forbidden` or `unmeasured` per field.
Label known reference defects separately; never make them a passing
target. A candidate must match every required observation and pass
admission. Missing capability or unavailable infrastructure is incomplete;
an observed violation fails even if another observation is missing.
Never drop or reorder a checkpoint to obtain a pass.

Report module, provided contract, candidate digest, projection lock,
profile and toolchain identities, campaign and simulator versions,
verdict, counts, failed obligation IDs, resource use and outstanding
effects. Keep detailed traces in the auditor's scope. Give the builder
visible tests and tool diagnostics, not hidden answers. To disclose a
case, review it into the visible examples and replace the held-out case.

The candidate digest is SHA-256 of canonical JSON for the ordered list
of `{path,digest}` records under `src/` relative to the module, using
the [lock encoding](contract.md#projection-and-adoption). Admit regular
source files only. Bind qualification to the candidate, lock, exact
contract, profile, toolchain, campaign and peer definitions. Changes to
any of them invalidate affected evidence. Re-run changed developer tests
separately. Notes never affect the digest, executable, or verdict.

## Resolve and assemble

An application declaration is a reviewed repository-relative YAML file outside module
outputs, using the same parsing and containment rules as repository config.
The following is the **selection request**, not the resolved lock:

```yaml
schema_version: 1
id: scheduler
roles:
  ledger: queue
  worker: executor
bindings:
  - {consumer: worker, family: queue, version: 2, provider: ledger}
exports:
  - {role: worker, family: execute, version: 1}
ports:
  - {role: ledger, port: launch, mock: launch-simulator/v1}
```

`roles` maps unique role IDs to module IDs. Here `executor` consumes
`queue` versions 1 or 2 with `reserve` and provides `execute/v1`;
`queue` provides both queue versions as in the
[declaration](contract.md#module-inventory). Every consumed family per
role needs exactly one binding and every declared external port exactly
one permitted mock. Reject extraneous bindings, missing roles, unsupported
versions or capabilities, duplicate writers to one state domain, and
unknown mocks. Two providers can serve the same family on distinct
edges. One module can implement several versions, but a v2 pass never
qualifies v1. Do not select by directory order or newest build.

Resolve the current candidate for each role from the selected immutable
source snapshot. Require a current passing result for each provided
version selected by a binding or exposed by the application. Explicitly
declare application-facing exports as an optional list of
`{role, family, version}`. Each role must provide at least one selected
binding or export. An ambiguous candidate, missing evidence or silent downgrade
blocks resolution. Return a canonical graph lock containing the request,
role-to-candidate mapping, selected contract and qualification digests,
mock definitions and state compatibility requirements. Its digest uses
the projection encoding. No build or deployment occurs during resolution.

Recheck the lock at assembly. Exercise the selected graph with simulated
ports, including races, restart, old readers, upgrades and rollback.
Only the downstream application binds real storage, CLI entrypoints,
network, shells and native services. It owns packaging, smoke checks
and release authorization. Requalify changed bindings and the assembled
application; never patch the decision logic in an adapter.
