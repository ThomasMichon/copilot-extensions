# Simulation checklist

[Audit workflow](../SKILL.md)

Use the declared public protocol. For the portable event profile a
decision takes `{contract, now, snapshot, event}` and returns
`{snapshot, reply, effects, timers}`. `now` is nonnegative logical
milliseconds, initial state may be null. Preserve exact JSON types,
omitted fields versus null, ordered arrays, unique string keys, Unicode
spelling and integers in `[-9007199254740991, 9007199254740991]`.
Reject duplicate keys, fractions, unsupported versions and unknown
envelope fields before commit. Domain refusals are observable replies.

## Admission and execution

- Allow only reviewed deterministic built-ins. No external packages,
  vendored substitutes, sibling imports, ambient files, network, shell,
  processes, environment, real clocks, native calls, dynamic loading or
  randomness. Inject time, entropy and peer observations as data. Enforce
  restrictions through compilation, import, execution and developer tests.
  A caught denied effect still fails. Test denials with instrumented peers.
- The trusted adapter owns toolchains, codecs, entrypoints and limits.
  Check code and effects separately. A syntax scan, sparse checkout or
  interpreter hook alone is not a sandbox. No implicit downloads or real
  fallback when a mock is missing.
- One event runs to completion without reentry or input mutation. Order
  by due time then insertion sequence. Jump to the next deadline instead
  of sleeping. Apply timer changes in order: `set` replaces the local ID
  with a new sequence, `cancel` removes a pending timer. Reject past due
  times. Fork equal-time orderings into separate histories.
- Commit the consumed event, revision, state, timers, receipt and outbox
  together. A losing writer releases no speculative result. Only committed
  intents reach simulated peers. Feed responses back as later events.
- Restart from serialized snapshots, clock, sequence, queue, timer
  generations, inbox, outbox, attempts and obligations. Compare fresh
  runtime and batched traces. Limit steps, same-time churn, bytes, memory
  and real time. Report cold startup separately from per-event cost.

## Fault schedule

Race two requests for the last slot. Allow either winner, never both.
Drop its reply, restart, replay the same key and change its body in a
separate branch. Require one admission, no replayed business effect and
a conflict for changed intent. A delivery receipt is not worker acceptance.

Share `(source, destination, key)` across direct and queued delivery.
Retry proven non-sends with bounded backoff. After an uncertain send,
rediscover and reconcile the original request. Retry identical requests
only with durable one-effect deduplication across concurrent duplicates,
restart and the full retry window. Test disconnect before delivery and
lost acknowledgment after admission. Without that guarantee, observe
and escalate rather than resend. Debounce only explicitly mergeable
refreshes. Never coalesce unrelated commands.

At exhaustion require a subject, owner, reason, next action, future
deadline and fallback. A suspended label or empty queue is insufficient.
Test later settlement and compensation without resetting the budget.
