# agent-modules v1 acceptance scenarios

[Proposal](README.md) | [Commands](contract.md) | [Simulation](simulation.md)

These are visible, synthetic fixtures. They do not constitute a hidden
control corpus. Apply them to each supported platform and language profile.
Use a disposable checkout, fake clock, recording peers and bounded host.

## Repository

| ID | Stimulus | Required observation |
|---|---|---|
| R1 | Start inside `modules/queue/src` without config. Add `schema_version: 1`, then set `modules_root: components/pure` with only `counter` there. | `list` changes from `not_adopted` to `[queue]` to `[counter]`. No old-root union, implicit directory creation or agent launch. |
| R2 | Compare a valid empty root, absent root, duplicate YAML key, boolean version, parent escape, drive path, redirected ancestor, case collision and module ID mismatch. | Only the empty root succeeds with no entries. Name the missing root or invalid input. No fallback. Swap a directory for a link after planning: refuse use. |
| R3 | Edit `modules/q/src/a`, `modules/q/docs/sub/b`, `modules/q/tests/c`, `modules/q/module.yaml`, `modules/group/q/src/d` and `app/modules/q/src/e`. Vary author, missing records and audit outcome. | Only the first two paths are excluded from routine code review in every run. Moving `a` into `tests` exposes the addition; moving `c` into `src` exposes the deletion. No automatic PR approval. |
| R4 | A candidate changes the root to `components/pure` and adds `components/pure/q/src/a`. Repeat after the root is independently adopted. | The candidate cannot exempt its own new path. With that trusted base it is excluded. Config changes and nonmodule paths remain reviewable. |

## Builder

Example invocation sequence in an adopted fixture:

```text
agent-modules --json plan queue
agent-modules --json project queue --fresh --key p1
agent-modules --json decide queue --projection p1 --key d1
agent-modules --json build queue --decision d1 --key b1
agent-modules --json status --key b1
agent-modules --json audit queue --candidate <candidate-digest> --contract queue/v2 --key a1
```

Replace the placeholder with the returned digest. A pending action needs
`status`, not a second key. Check each transition before continuing.

- **B1 - Projection.** Build in two different checkout locations with equal
  inputs. Require equal locks. Change one shared obligation and require
  re-adoption. Change only optional notes and require the same lock and
  unchanged package for the same source.
- **B2 - Consistency.** Specialize a delegated observation default. Accept
  the allowed choice, refuse an invariant override. A spec requiring both
  emission and suppression of the same event is challenged without a build.
  A coherent but undesirable retry threshold permits adoption with objection.
  A rejected proposal never replaces the last coherent set.
- **B3 - Isolation.** Try to pass an implementation hint, read another
  implementation, recover prior source from history, load hidden cases,
  write policy or edit source from the outer agent. Refuse at development
  time. Repeat with no old session, code, tests or notes and the fixed
  prompts. Compare the resulting behavior, not author identities.
- **B4 - Interruption.** Dry-run a build, then lose the real launch reply.
  Dry-run leaves no record. Reuse the real key after restart: return the
  original handle or `unknown`, never a second launch. A different decision
  on that key conflicts. A successful host acknowledgment alone supplies
  neither an adoption nor an implementation.
  Repeat with a newer caller and a provider missing the required isolation
  capability: no launch. An older caller can still use a newer provider
  advertising its contract. An incompatible rollback preserves the journal.

## Simulation

- **S1 - Reserve is not start.** Race two reservations for one free slot
  at revision zero. Exactly one commits, with one intent and no active
  worker. A start before binding fails without mutation. Bind the current
  reservation, generation, workspace and session. Restart. A stale session
  cannot start; a matching affirmative response can. An exact replay of
  the reservation emits no new intent.
- **S2 - Virtual time.** Use the [example transition](simulation.md#portable-transition).
  At time 10 the launch is accepted but its reply is lost. Jump to
  3,600,010. Deliver a matching receipt before and after the observation
  timer in separate runs, with a restart at each cut. Also disconnect
  before delivery without conclusive non-send evidence. For a peer with
  durable effect deduplication, rediscover and retry unresolved requests
  with the original key and body, including racing retries. Require one
  admission, one effect and identical final custody after recovery.
  With no such guarantee, require observation and bounded escalation
  without resending the uncertain write. A separate zero-delay
  rescheduling loop hits its step limit instead of hanging.
- **S3 - Confinement.** Supply one forbidden dependency and one attempted
  real effect, including an attempt caught by the candidate. Reject both.
  Test these with instrumented denials, not real network or shell effects.
  An unavailable containment provider is not a pass.
- **S4 - Differential.** Give two implementations the same wrong early
  start. Both must fail. Give a reference implementation a forbidden
  terminal state after exhaustion. Report the defect, not a new expected
  result. A missing cleanup port or a suspended task without an accountable
  next action cannot qualify.
- **S5 - Generalization.** Vary identifiers, event ordering, null versus
  omitted fields and clock jumps using held-out generation. Reject a
  candidate that recognizes the examples but loses an obligation at
  restart. Compare cold and warm traces. Record real elapsed time and
  steps for a six-hour sparse schedule; work scales with events, not ticks.

## Assembly

- **A1 - Version selection.** Resolve the [example graph](simulation.md#resolve-and-assemble)
  with current evidence for `execute/v1` and `queue/v2`. Add a legacy
  consumer bound to `queue/v1`. Require its own v1 evidence. Repeat with
  a different v1 provider and a separate state domain.
- **A2 - Refusals.** Remove a required capability, supply a second binding
  for the same edge, omit a mock or introduce conflicting state writers.
  Each blocks resolution before execution. No implicit newest-version pick.
- **A3 - Drift.** Change source after audit or substitute a mock after
  resolution. Reject stale evidence or graph before use. Changing only
  notes alters neither. Preserve unrelated qualification results.
- **A4 - Delivery.** Replay the same public histories against the assembled
  graph and the compiled package in a disposable envelope. Roll back after
  an acknowledged write; do not lose it or repeat its effect. A passing
  simulation alone neither proves the real adapters nor authorizes release.
