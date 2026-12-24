# Delegated-agent contract

This document freezes the semantic baseline for controlling an agent through
agent-bridge. It separates what the bridge **does today** from the compact
delegation contract it is converging toward.

The target is native-sub-agent-like control semantics over agent-bridge's
broader execution substrate. It does not replace the existing CLI, HTTP/SSE,
ACP, Session Host, or future AHP contracts. It gives those surfaces one shared
meaning for identity, reading, steering, waiting, interruption, and retirement.

## Contract ownership

| Concern | Owner |
|---------|-------|
| Delegated-agent lifecycle, caller relationships, attention reasons, and logical-message semantics | This document and [#1449](https://github.com/ThomasMichon/copilot-extensions/issues/1449) |
| Version provenance, negotiation, tolerant readers, writer fencing, and mixed-version gates | [#1460](https://github.com/ThomasMichon/copilot-extensions/issues/1460) and [#1468](https://github.com/ThomasMichon/copilot-extensions/issues/1468) |
| Immutable event and projection references | [#1138](https://github.com/ThomasMichon/copilot-extensions/issues/1138) |
| Bounded progress/liveness inspection | [#1045](https://github.com/ThomasMichon/copilot-extensions/issues/1045) |
| Terminal reconciliation after transport loss | [#22](https://github.com/ThomasMichon/copilot-extensions/issues/22) |
| Session handoff mechanics | [#112](https://github.com/ThomasMichon/copilot-extensions/issues/112) |
| Interactive-session ownership and lease state | [#48](https://github.com/ThomasMichon/copilot-extensions/issues/48) and [#60](https://github.com/ThomasMichon/copilot-extensions/issues/60) |
| Managed worktree identity, current session head, and predecessor/successor lineage | agent-worktrees ground layer and [#84](https://github.com/ThomasMichon/copilot-extensions/issues/84) |
| AHP methods, state, capabilities, and native-host interoperability | [#1266](https://github.com/ThomasMichon/copilot-extensions/issues/1266) |

No new writer or default may rely on the target contract until its selected
generation is registered and gated through #1460/#1468.

## Current surface

The current bridge exposes session-oriented mechanisms rather than one
delegated-agent facade.

| Intent | Current CLI | Current authenticated API | Current result |
|--------|-------------|---------------------------|----------------|
| Create a fresh session | `create <agent> [prompt]` | `POST /api/v1/sessions` with `force_new` as needed | Bridge `session_id`, generated display name, session status |
| Reuse or create for this caller | `send <agent> <prompt>` | Client-side resolve/reuse followed by session creation when absent | Existing or new bridge session |
| Submit a turn | `send <session> <prompt>` | `POST /api/v1/sessions/{id}/turns` | Immediate `turn_index`, or a queued result when `queue=true` |
| Accept ordinary managed input without lifecycle effects | `BridgeClient.submit_managed_message` (CLI resolver adoption remains separate) | `POST /api/v1/sessions/{id}/messages`, capability `durable_managed_messages: 1` | [Original durable queue receipt](managed-message-acceptance.md), independent of carrier and turn admission |
| Retry an exact native follow-up | Standard `send` with `--expected-native-session-id` and `--idempotency-key` | `POST .../turns/native-bound/send`, protocol 51 | Original native turn receipt; a stopped context is strictly resumed without recreation |
| Observe an exact native follow-up without sending | Standard native `send` with `--receipt-only` | `POST .../turns/native-bound/send/receipt`, HTTP 51 plus `native_send_receipt: 1` | Historical admission only; missing evidence stays unproven, even for a stopped or busy session |
| Settle an original keyed native send | Standard native `send` with `--settle-native-send` | `POST .../turns/native-bound/send/settle`, HTTP 51 plus `native_send_settlement: 1` | Original acceptance, or owner-proved and persistently fenced non-admission; never sends or resumes |
| Handle a busy hosted session | Default `send` refuses (exit 75; with `--json`, `outcome: refused_busy`); `send ... --queue` preserves the turn; `send ... --force` ends/replaces it | Default prompt submission returns 409; `queue=true` persists FIFO work | Reject, queue identity/position, or a fresh unlinked session depending on the explicit mode; `send --json` names the hosted result as `delivered`, `queued`, or a `refused_*` with a distinct exit code. Represented sends use receipt stages `admitted`, `sdk_accepted`, or `consumed`, or `duplicate`; `steered`, `interrupted`, and `accepted` are legacy-daemon outcomes, not current receipt evidence. |
| Manage pending prompts | Queue flags through `send` | Queue snapshot, delete-one, and clear-all endpoints | Durable FIFO queue maintenance |
| Observe a live turn | attached `send`, bare `wait`, or following `read` | `GET .../events` plus cursor acknowledgement | Collapsed event stream |
| Wait for selected attention | `wait --attention REASON` / `--all-attention`, optionally `--json` and `--position` | Authenticated `GET .../attention` with repeatable reasons, opaque position, and bounded timeout | Structured earliest-boundary settlement; human mode flushes the SSE feed through the boundary, JSON mode remains cursor-neutral |
| Read accumulated events | `read`, `read --since`, `--tail`, `--range`, or `--event` | `GET .../events` or `GET .../events/range` (or `GET .../events?before=<id>&limit=<n>` for a JSON backward page, protocol 23+) | Event records; random access does not move the caller cursor |
| Read a bounded accumulated result | `result`, optionally from an opaque `--position` or with explicit `--expand` | `GET .../result` and `GET .../result/detail` | Current state, latest completed result, collapsed incremental work, and a cursor-neutral opaque next position |
| Inspect the downstream transcript without launching ACP | `peek` | Target-execution helper, not a public session route | Bounded Copilot `events.jsonl` snapshot and reuse verdict |
| Ask what a session is doing now | `presence` (also `peek --json`'s `presence` block) | Target-execution helper, not a public session route | `busy` \| `awaiting_input` \| `idle` \| `absent` \| `unknown`, read from the transcript (never self-reported), with the last event, mode, pending permissions and confidence |
| Ask what sessions reported spending | `usage` (also `peek --json`'s `usage` block) | Target-execution helper, not a public session route | Premium requests and AIU (tokens once shut down), cumulative per session, read from the transcript; unreported is "not reported", never zero, and the rollup names its coverage |
| Inspect current state | `status`, `session-usage`, `sessions` | Session, status, usage, queue, and cursor endpoints | Session/process/usage/progress fields |
| Interrupt one turn | control API; destructive `send --force` is a separate replacement path | `POST .../interrupt` | Current turn receives ACP `session/cancel`; session remains usable |
| Stop and preserve | `stop`; `stop --grace S` first queues a wind-down notice and waits up to S for it to run, `--force` skips it | `POST .../stop` (the notice uses `queue=true`, `no_resume=true` turns, HTTP generation 25, and the queue delete endpoint) | Session becomes `stopped` and remains resumable; `--json` reports `requested`/`acknowledged`/`provider_stopped`/`confirmed` phases, and a stopped or gone session is an idempotent no-op |
| Resume | `resume` or automatic resume on later send | `POST .../resume` | Session returns to `idle` when recovery succeeds |
| End and remove | `end` | `DELETE /api/v1/sessions/{id}` | Bridge-owned session state is retired |
| Answer agent input | `answer` | `POST .../ask-user` | Parked elicitation resumes |
| Answer an exact live interactive question | `questions`, then `answer` with request and generation | `GET /api/v1/live-sessions/{id}/questions`, `POST .../questions/answers` | [Native question acceptance](live-question-answers.md), not a message receipt or permission grant |
| Answer a manual permission | No dedicated CLI verb yet | `POST .../permission` with correlated request and option IDs | Parked permission resumes and emits durable resolution |
| Hand off context | `handoff` | `POST .../handoff` | A successor session is created and linked |
| Rebuild a damaged relay log | No CLI verb; the watchdog may trigger it internally | Authenticated `POST .../resync` | Event log is rebuilt from downstream replay and delivery cursors reset |
| Message a represented interactive session | `send <live-handle>`; optional `--wait-reply` | `POST /api/v1/live-sessions/{id}/messages` | Immediate admission receipt; SDK acceptance and consumption are distinct; optional bounded post-consumption reply evidence requires HTTP protocol 39 |
| Observe a busy represented peer | `read <live-handle> --message-id N --json` | `GET .../result` plus `GET .../messages/{id}/inspection` when supported, otherwise `GET .../messages/{id}/receipt` | Bounded activity, pending inbox metadata, recent output and the original message with its unchanged receipt; body inspection requires `live_message_inspection: 1` |
| Wait for represented delivery, not turn end | `send <live-handle> --wait --wait-timeout 120` | `POST .../delivery`, capability `live_delivery_observation: 1` | Exact consumption, fresh pending question/permission/mute observation, or accepted timeout; no reply required |
| Re-observe the same delivery | `delivery-receipt <original-session-id> <message-id> [--timeout 120]` | `POST .../messages/{id}/delivery`, same capability | Receipt plus current delivery attention without another prompt or cursor movement |
| Admit an exact live CLI prompt | `send <exact-session-id> --live-exact` with the exact expected session, key, sender and stdin prompt | `POST .../messages/keyed-exact/v1`, capability `live_keyed_receipt: 1` | Original live inbox receipt; no alias, ACP, queue or native replacement |
| Observe an exact keyed live CLI prompt | Same binding with `--live-receipt-only` | `POST .../messages/keyed-receipt/v1`, same capability | Read-only retained receipt; a miss is unproven, not permission to send |
| Notify one exact live CLI native | `send <exact-session-id> --live-exact-notify --kind notify`, same exact binding | `POST .../messages/exact-notify/v1`, capability `live_exact_notify: 1` | Informational inbox admission only; no alias, work-bearing prompt, ACP or replacement |
| Subscribe to selected-agent status | `BridgeClient.status_*` methods | `/api/v1/status`, capability `host_status_feed: 1` | [Bounded metadata feed, explicit acknowledgement and one coalesced existing-inbox notice](host-status-feed.md); shared host carrier streams, not per-agent polling |

Against older daemons, receipt-only sends retain legacy outcomes without
receipt evidence. Explicit reply waiting refuses before submitting a message
(`refused_unavailable`, reason `unsupported_protocol`, exit 69), rather than
reporting an unrelated completed turn as a reply.
Versioned receipt, reply-wait and represented-result requests re-probe their
protocol floor before every attempt, including cutover retries. Capability
preflight refreshes memoized protocol evidence before rejecting an
upgraded daemon. Represented read/result dispatch rechecks a negative capability
gate before selecting the legacy hosted surface; a cached positive still enters
the fresh resolver guard, so downgrade refusal does not become an ACP fallback.
A synthetic admission receipt whose evidence is no longer current does not advertise a
message-specific receipt read; the CLI instead offers session-state inspection.

### Original admitted-message inspection

`read SESSION --message-id N` adds `message_body` alongside the existing
`message_receipt`. The body is the original admitted input, not a reply or
proof that the receiver understood it. The authenticated
`GET /api/v1/live-sessions/SESSION/messages/N/inspection` route requires
`live_message_inspection: 1` on a daemon supporting HTTP protocol 39 or later.
The client checks the serving endpoint's capability before each attempt,
including a retry after cutover. This is additive; receipt-only callers and
the receipt endpoint retain their existing contract.

The route matches the stored session or the immutable original admission
target. It does not follow session aliases. A wrong session/message pair
returns 404. Control bodies are withheld. Other bodies return an attributed
prefix, original character count, returned character count and truncation flag.
The default body limit is 4,000 characters, with an explicit range of 1 through
20,000. The CLI's `--max-text-chars` also bounds this body independently of the
result snapshot. Inspection neither acknowledges nor submits input, moves a
cursor, changes lifecycle state, nor enrolls a receiver.

The result-target resolver returns `message_inspection_session_id` with the
snapshot target. A worktree handle pins both reads to the selected session;
an original session alias keeps its original inspection identity even when
the result snapshot resolves to a successor. The CLI uses that single
resolution, not a second registration lookup. Without the additive resolver
field, it retains the caller's original target rather than guessing an alias.

An older provider retains the receipt-only CLI read and reports
`message_body.availability: unsupported_by_daemon`; an exact inspection miss
reports `not_found_for_exact_session`. Neither result means the body is empty
or the message was not admitted. Other provider failures remain errors rather
than becoming receipt-only success. Existing receipt lookup may retain alias
semantics; a receipt alone is not evidence that a different session owns the
original body. When the body read misses, the CLI looks up the receipt under
the original inspection identity first and then under the represented session.
A 404 from both reports `message_receipt: null`; any other receipt failure
remains an error.

The message-specific read also works after the live registration is gone.
The CLI then uses the caller's exact target as both the inspection and receipt
identity and reports `live_registration: not_found`. A daemon without
live-message receipt support refuses before any lookup. The command exits 1
when it finds neither a retained receipt nor an available or withheld body.
Session-state output (activity, pending inbox and recent output) is not part of
this retained-evidence read.

Explicit [native-send settlement](native-send-settlement.md) uses the original
journal and a persistent original-key exclusion through a negotiated front door.
Receipt-only observation still cannot turn missing evidence into non-admission.

Represented-message consumption removes the input from delivery polling even
when its separate SDK acknowledgement is lost; it never fabricates that
acknowledgement. Idle-only acquisition treats unconsumed prompts as pending work,
including SDK-accepted inputs. A delayed acknowledgement records SDK acceptance
but cannot overwrite an idle boundary already observed after consumption.
Migration retains historical SDK-acceptance evidence without inventing
consumption or classifying old acknowledged history as newly pending work.
Newly admitted inputs carry explicit consumption-tracking provenance.

### Model-facing delivery and pending input

`send --wait` is an explicit, finite **delivery** wait for a represented live
session. It is mutually exclusive with `--no-wait` and `--wait-reply`.
`--wait-timeout` accepts 0 through 600 seconds, default 120. Ordinary sends still
return admission immediately; `--wait-reply` retains its existing separate
post-consumption reply contract. Prepared plugin-startup readiness and fenced
native/receipt-only send modes cannot be combined with `--wait`.

The `live_delivery_observation: 1` capability is selected against the running
daemon and pinned endpoint before the new request. An older daemon or supported
rollback refuses before admission; there is no legacy-send fallback. The first
local provider does not support qualified remote `--wait`: that combination
refuses before sending, rather than silently waiting on another daemon.
Existing qualified remote admission and `--wait-reply` are unchanged.

JSON send output retains its ordinary receipt/outcome and adds
`delivery_observation`, containing `receipt`, `attention` and an `outcome` of
`consumed`, `blocked`, `timeout`, `detached` or `unavailable`. `consumed` is
attributed root `user.message` evidence: the input became model-facing agent-loop
input, not merely SDK-accepted pending text. It is **not** proof of network
transmission, model understanding, an answer or task completion. No unsupported
SDK callback hook is registered. Consumption settles the wait even if a later
question is pending; monotonic receipt facts do not regress with attention.

The extension publishes metadata-only current root question/permission
categories and inbox mute state, process-fenced to the native registration.
Pending requests never become remotely answerable through this API.
Snapshots expire after 15 seconds and are lost on daemon restart. A missing,
stale or different-incarnation snapshot means `attention.state: unknown`,
not ready. An extension joining mid-turn does not infer that an unseen older
question is absent; root idle establishes a complete observation. Partial
observations can still positively report a pending request. Tool/model-turn
completion alone does not clear unrelated pending input.

For an unstarted interrupt owned by a compatible native inbox, the waiter also
observes the existing admission fences. `prior_native_input` reports another
started input whose consumption remains unconfirmed; `native_control_admission`
reports unavailable control admission. These additive `blocked` reason codes
reuse the effect owner's checks without starting a handoff, calling the SDK,
aborting, replaying input or changing a receipt. A fresh extension snapshot
cannot override those fences. Observing consumption or restoring admission
through its existing owner can clear them; reading the receipt cannot.
Owning writable schema preparation supplies a partial index for the same
unconsumed-handoff predicate, keeping settled history out of each lookup.
This derived index adds no table columns or schema-version requirement.
Older providers can lack these additional diagnoses. Neither `ready` nor an
SDK-accepted receipt alone proves model-facing consumption or grants an effect.

Publication uses the existing two-second inbox timer: meaningful changes
publish on its next tick, unchanged snapshots refresh at most once per six
seconds, and optional capability discovery is cached for 30 seconds. Event
callbacks do bounded in-memory bookkeeping only; no transcript read, native
RPC, subprocess or network I/O runs on the callback. A delivery waiter reads
its local exact receipt and admission metadata at most four times per second
while attached.
It never waits on or polls remote transcript files.

Accepted `blocked` and timeout results exit successfully and retain the original
message ID. Inspect it with `delivery-receipt`; **do not resend** to obtain a
later stage. That read has a zero-second default timeout and never admits a
message. Retirement can make current evidence unavailable without revoking an
already-returned admission fact. Extension payload installation does not reload
an existing session's code; fresh observations require its normally authorized
extension load/reload, not a session replacement.

### Exact live CLI inbox admission and observation

These opt-in operations address the **actual original CLI session ID**, not a
worktree handle or an ACP Bridge/native pair. Both freshly negotiate
`/health.capabilities.live_keyed_receipt: 1` and use distinct strict version-1
routes. An older provider or rollback refuses without a general-send fallback.
They never ensure a daemon, resume a native or retry an unknown request.

```bash
agent-bridge --json send <exact-session-id> --live-exact \
  --expected-session-id <same-session-id> --idempotency-key <original-key> \
  --sender <original-sender> --prompt-file - --no-wait
```

Admission uses the existing inbox transaction and checks the raw original
session identity in its insert and persists `live_messages.exact_session`.
Writable schema-40 preparation adds this provenance with a false default for
legacy rows and upgrades the existing canonical inbox input guard. That guard
retains the exact flag, raw native ID and original input, and its changed
definition makes schema-38/39 cold writable readers refuse before opening the
inbox. Intermediate migrations from pre-30 storage retain the legacy input
guard at every committed version-30 through version-39 checkpoint; interrupted
startup can reopen and resume until the atomic version-40 replacement.
Rollback therefore requires the current schema owner, not merely refusing
new exact endpoints; already-admitted inputs remain protected. Read-only
adoption requires prepared storage. Exact rows stay at
the original native during same-process conversation rollover. A successor's
poll, acknowledgement or consumption cannot deliver or settle them. Original
receipt reads and delayed original acknowledgement remain possible; an old
alias poll does not inject the retained prompt into its successor. Legacy
messages retain their alias-following behavior. Only an `exact_native=true` poll
returns exact inputs, carrying the exact flag and original native ID; old
extensions cannot ignore unfamiliar provenance and inject those inputs.
The extension observes actual SDK metadata and checks
the independent current native identity immediately before each exact SDK send,
including replay after an interrupt and later messages in an awaited batch.
An interrupt restores the whole acknowledged replay batch to tracking before
any awaited metadata observation or SDK send. A rejection retains all
unconsumed inputs for a later interrupt; only observed root `user.message`
events remove them, without delivering exact inputs into a successor.
Consumption is rechecked after each awaited metadata observation, immediately
before replay, so a delayed root event cannot cause consumed input to be resent.
The existing in-flight helper also observes consumption throughout the active
poll, delivery and acknowledgement scope. If an acknowledgement failed,
consumed polled redelivery retries that acknowledgement without another SDK
send or interrupt. Active observations survive bounded history eviction and
refresh the existing consumption cache for the polled inputs on exit; the
observer always closes, including after fetch, send or acknowledgement failure.
Rejected rollover registration cannot restore the previous native identity;
held inputs are not acknowledged as delivered.
The input is `prompt`-kind with `steer` delivery; there is no
hosted pending-prompt queue, force, replacement or alternate transport.
Idempotent replay returns only the already-admitted original message.

Replace `--live-exact` with `--live-receipt-only` to inspect the original
session/key/sender/prompt without writing, moving a cursor or following aliases.
Both routes return `live-keyed-receipt/v1`, version 1, the exact binding and
`receipt`. A retained receipt carries its original message ID and admission,
SDK-acceptance or consumption stage. `receipt: null` means unproven, including
after historical evidence was removed; it never means no effect or authorizes
another send. A changed retained prompt or sender conflicts.
Admission, consumption and semantic acceptance remain separate facts.

The separate `--live-exact-notify --kind notify` operation uses the same exact
session/key/sender/body binding but independently negotiates
`/health.capabilities.live_exact_notify: 1`. It retains informational `notify`
intent with `steer` delivery through the existing inbox owner and returns
`live-exact-notify/v1`, version 1, the binding and original `admission`.
It never resolves a worktree, follows an alias, ensures or resumes a daemon,
queues hosted work or falls back to the prompt-only exact operation.
Rollover between a liveness probe and admission refuses the old target;
rollover after admission retains the original notification at its native.
Missing support, malformed responses and transport loss are unproven and do
not authorize a substitute send. Non-exact notifications keep their existing
current-worktree semantics.

### Exact native follow-ups through ordinary send

The standard `send` command accepts a retained native conversation fence together
with an idempotency key. Protocol 51 owns this combination. The caller supplies
only the target, prompt and key; it does not construct an allocation/startup
invocation or select an interactive inbox. Native aliases resolve to the actual
hosted session and the daemon rechecks the native identity under its turn lock.

The existing turn journal retains the key, exact prompt, native identity and
original admission receipt. Repeating the same request returns that receipt,
including after a lost reply; changed intent conflicts. A stopped context uses
strict resume with recreation disabled and is checked again before admission.
Failure never authorizes a different native conversation or an inbox fallback.
The native turn receives the unchanged prompt text; Bridge retains the caller
and `agent-bridge` source in its journal/event metadata, not an inbox envelope
or a claim that the input came from a human.
The receipt proves turn admission, not native consumption or semantic completion.

This guarded combination currently refuses a busy target and does not support
`--queue` or `--force`. Unkeyed sends and the ordinary hosted FIFO queue retain
their previous behavior. An older daemon refuses the new combination before
effects; package or payload freshness alone is not support evidence.

For keyed native sends, a failed daemon ensure or unavailable read-only
client/target discovery can establish that this CLI never attempted native
admission. The selected CLI then exits 69 with the existing
`refused_unavailable` outcome, `reason: native_send_not_attempted`,
`retryable: true`, and additive `native_send_refusal_version: 1`,
`admission_status: not_attempted`, `native_session_id` and `invocation_key`
fields. `target` retains the requested Bridge handle. This is a versioned
no-send proof for that request, not evidence that an earlier unknown send
was absent. No new daemon protocol, command option or preflight subprocess
is required; the ordinary ensure and read-only discovery are reused.

An older CLI's untyped failure, an interrupted CLI, timeout, malformed output,
or a failure after the admission POST was attempted does not supply that
proof. The existing unknown/receipt-recovery path remains authoritative.
Upgraded consumers may recognize this optional refusal while retaining their
old conservative behavior with earlier CLIs or a rollback. Existing busy
refusals and all non-native commands keep their previous behavior.

For a caller that must not resume a stopped context, `--no-resume` requires
both the native fence and idempotency key. The receiving daemon must advertise
`native_send_no_resume: 1`; the client freshly checks it before each send or
receipt request. The optional JSON `no_resume: true` is retained in the operation
facts and enforced under the same turn-start lock as admission. A native that
stops after the caller's status probe refuses with `native_session_stopped`;
no resume, replacement or turn is attempted. An already-retained exact receipt
can still be read while stopped. Omission preserves strict-resume behavior and
the original fact shape, so existing calls and receipts are unchanged.

For Windows elevated sessions relayed through the elevated sub-daemon, the
primary Bridge holds the sub-daemon's shorter relay ID in `acp_session_id`
rather than the inner Copilot native UUID. Passing that inner UUID to
`--expected-native-session-id` continues to refuse fail-closed with
`expected_native_mismatch` (exit 69, `retryable: false`). See
[elevated Windows sessions after resume](session-stop-and-resume.md#elevated-windows-sessions-after-resume)
for the supported keyed follow-up (`--project <repo> send <bridge-id> --key <key>`)
and recovery without dropping `--key` or changing conversations.

#### Read-only ordinary-send receipt observation

The optional `native_send_receipt` capability (version 1, HTTP baseline 51)
adds an observation-only mode, separate from retrying admission:

```bash
agent-bridge --json send <bridge-session> \
  --expected-native-session-id <native-session> --idempotency-key <original-key> \
  --caller <original-caller> --prompt-file - --receipt-only --no-wait
```

Stdin must contain the exact original prompt. Use the original **Bridge session
ID**, not an alias or worktree resolver. The route accepts the same
`NativeSendPrompt` JSON as ordinary keyed send:
`{"invocation_key":"original-key","expected_native_session_id":"native-session","prompt":"original prompt","caller_id":"original-caller"}`.
The holder lock fences the Bridge/native identity and the turn journal checks
the original key, prompt and caller. A stopped or busy session remains unchanged;
no observation resumes, recreates, submits, queues, or falls back to another
transport. This also applies during daemon draining.

A found receipt returns HTTP 200:
`{"version":1,"session_id":"bridge-session","native_session_id":"native-session","invocation_key":"original-key","turn_index":0,"queued":false,"admission":"accepted"}`.
The CLI adds `"outcome":"accepted"` and exits 0. This proves only historical
admission, not consumption, a current running turn, or completion.

A missing receipt returns HTTP 404
`{"detail":{"code":"native_receipt_missing"}}`. The CLI exits 69 with
`"outcome":"refused_unavailable"`, `"reason":"native_receipt_missing"` and
`"retryable":false`. This means **unproven**, never `not_sent` or no-effect
evidence; do not turn an observation miss into a new send. Missing session
history similarly returns 404 `native_session_unavailable`. Changed native
identity, caller, prompt or Bridge binding refuses with 409; a different key
without retained evidence remains a 404 miss. Malformed or corrupt retained
history refuses with 409 rather than granting fresh admission.

The CLI freshly checks the receiving daemon's advertised protocol and
`/health.capabilities.native_send_receipt` before every request attempt.
Providers below HTTP 51 or without integer capability version 1 or newer refuse
before the receipt POST. The base HTTP generation stays 51: this optional
capability does not invalidate existing ordinary-send generation evidence. Invalid
native identity/key or mixed delivery options refuse before connecting.
Ordinary and keyed-invocation receipt-only commands construct their client
with daemon ensure disabled. An unavailable Bridge remains unavailable; the
query cannot start it and trigger startup recovery or retained-host prompts.
Malformed receipt replies or observation transport failures remain `"unknown"`
(exit 70, reason `native_receipt_unproven`). Existing
`--native-invocation-file ... --receipt-only` keeps its protocol-45 endpoint,
binding checks, output and mixed-option restrictions.

Only receipts actually retained by the original ordinary-send operation can be
observed. This capability cannot retroactively qualify legacy or otherwise
unknown historical sends, and no missing receipt proves that a send had no effect.

Source anchors:

- CLI grammar and behavior: `src/agent_bridge/__main__.py`.
- Public request/response models: `src/agent_bridge/models.py`.
- Hosted-session routes: `src/agent_bridge/routes/sessions.py`.
- Represented-session inbox: `src/agent_bridge/routes/live_sessions.py`.
- Lifecycle, queueing, handoff, and prompt execution:
  `src/agent_bridge/session_manager.py`.
- Durable session, event, cursor, prompt, and live-message records:
  `src/agent_bridge/db.py`.

## Current identity model

Several identifiers coexist today:

| Identity | Meaning today | Stability |
|----------|---------------|-----------|
| `agent_name` | Resolver/catalog target selected by a caller | Stable catalog name, not a conversation |
| bridge `session_id` | Primary CLI/HTTP handle for one bridge session row | Durable across stop/resume; explicit handoff creates a successor; `send --force` may instead replace a busy session without a succession link |
| ACP `session_id` | Downstream runtime's persisted conversation identity | Internal to the bridge session; may be recreated only through explicit recovery behavior |
| `worktree_id` | Ground-layer working-body identity, ownership boundary, and session-head scope | May host a succession of bridge-owned or interactive sessions |
| `caller_id` | Caller-affinity and delivery-cursor key | Stable only when the caller supplies or resolves it consistently |
| `caller_session_id` | Informational id of the Copilot session that created the bridge session (`COPILOT_AGENT_SESSION_ID`); never used for reuse or cursors | Fixed at creation; carried to handoff successors; echoed in the create response; sent only to HTTP protocol v24+ daemons; `null` when absent or invalid |
| live interactive `session_id` | Extension registration for one running CLI process | Lease-bound and invalidated by expiry/takeover |
| worktree handle | Resolves the current ground-layer head for owned resume/handoff and the current registration for represented messaging | Stable cross-handoff address when the managed worktree is authoritative |

The target contract exposes a **logical delegated-agent reference** derived
from an existing authority rather than adding a rival mutable identity:

- For a managed worktree, the qualified ground-layer worktree identity and its
  current head/lineage are authoritative.
- For a target with no managed worktree, the initial bridge session is the
  lineage root and bridge-owned succession links remain authoritative.
- One logical delegate reference names one caller-visible line of work.
- Stop/resume preserves both logical delegate and bridge session identity.
- Handoff preserves the logical delegate but creates an explicit successor
  bridge session.
- The result of every control operation carries both the logical delegate ID
  and current bridge session ID.
- A caller never infers logical identity from PID, transport, host, venue, or
  ACP session ID, and the bridge does not copy the ground layer's current-head
  state into a second authority.

Until the compact reference is exposed uniformly, callers use the current
bridge `session_id` for one hosted session or the authoritative worktree handle
when they need to follow a managed succession chain. The implementation gap is
uniform projection, not invention of another lineage store.

For ACP bridge-as-agent callers, `session/new` now also carries a small
`_meta["agent-bridge"].role` hint: `"owner"` when the bridge spawned a fresh
session for this connection, `"guest"` when this ACP connection adopted an
already-existing bridge session -- either explicitly (`/acp/session/<id>`) or by
automatically joining an occupied singleton-slot target (today `dispatch:`
first) instead of racing a second owner. The hint is descriptive, not a second
identity surface.

## Current lifecycle

`SessionStatus` currently defines:

```text
created -> starting -> idle <-> running -> stopping -> stopped
                   \                    \             \
                    +--------------------+-------------> failed / ended
```

The exact reachable transitions are owned by `SessionManager`; the diagram is a
semantic summary, not a replacement state machine.

Session status, turn status, transport liveness, and caller attention are
different axes:

- **Session status** says whether the bridge session is starting, usable,
  running, stopped, failed, or ended.
- **Turn state** says whether one submitted prompt is active or settled.
- **Transport liveness** says whether the daemon, Session Host, downstream
  child, and ACP path remain reachable.
- **Attention** says whether a retained caller should be released to act.

Later implementations must not encode all four meanings in one overloaded
status enum.

## Current caller relationships

| Relationship | Current behavior | Target meaning |
|--------------|------------------|----------------|
| Attached | `send`, `wait`, or following `read` keeps a CLI process consuming the event stream | The process is an active attention subscription and may be released at a selected boundary |
| Observer | Status and random-access reads inspect durable state without owning the turn | Reads do not create a future wake-up relationship or advance another caller's cursor |
| Represented interactive peer | A registered CLI extension polls a durable inbox and may inject a `session.send` turn | Prompt control is experimental until single-stream admission is proven |
| Detached | `--no-wait` returns after creation/submission | Work continues durably, but the bridge cannot later wake a caller invocation that no longer exists |

An attached operating-system process is currently the reliable bridge from
external completion back into a host agent's scheduler. Durable state preserves
the target; it does not manufacture a callback into a disappeared caller.

## Current wait behavior

Current `wait` means **wait for the current turn to settle**:

- It follows the SSE stream and caller delivery cursor.
- It returns when the session is `idle`, `stopped`, `ended`, or `failed` and no
  unread events remain beyond the local cursor.
- Recoverable service reconnection is retried and resumes from the acknowledged
  cursor.
- `ask_user_request` and permission events are observable, but they are not a
  first-class structured wait result; a parked request may leave the turn
  running.
- A timeout returns control while the remote turn may still be running.

Bare `wait` deliberately remains narrower than the explicit attention contract
for compatibility.

## Target attention contract

An **attention subscription** is an attached relationship with a declared set
of reasons that release the caller. It is separate from event delivery and from
session lifecycle.

The stable semantic reasons are:

| Reason | Meaning |
|--------|---------|
| `turn_complete` | The selected turn settled normally and its bounded result is available |
| `turn_cancelled` | The selected turn settled because it was explicitly interrupted |
| `failed` | The turn or logical delegate reached a non-recoverable failure |
| `input_required` | The agent is parked on an elicitation requiring caller input |
| `permission_required` | The agent is parked on a permission decision that the current host cannot resolve |
| `unreachable` | Recovery policy has exhausted a loss of reachability; a transient reconnect attempt is not this reason |
| `policy_required` | Context pressure, ownership conflict, or another declared policy requires a caller decision |
| `contract_changed` | A successor or recovered session cannot continue under the subscriber's selected contract |
| `stopped` | The session was deliberately preserved but is not currently executing |
| `ended` | The logical delegate or its current session was deliberately retired |

The reason-source matrix is:

| Reason | Durable authority | Correlation and resolution | Restart and current availability | Prerequisite owner |
|--------|-------------------|----------------------------|----------------------------------|--------------------|
| `turn_complete` | First selected `turn_complete` event with a normal stop reason, paired with the completed turn row | Event boundary and bounded result reference | Durable and replayable | agent-bridge |
| `turn_cancelled` | `turn_complete.stop_reason` only when it explicitly proves cancellation; a generic `interrupted` event is evidence-limited | Event boundary and bounded result reference | Durable and replayable | agent-bridge |
| `failed` | Terminal `session_state_changed(status=failed)` plus its fatal/terminal evidence | Session and terminal event boundary | Durable and replayable; generic `error` does not settle | #22 for complete production evidence |
| `input_required` | `ask_user_request` | `tool_call_id`; `ask_user_resolved` or `ask_user_withdrawn` reports current availability | Boundary is durable; answerability is live and becomes `unknown_after_restart` when it cannot be recovered | agent-bridge |
| `permission_required` | Correlated `permission_request` | Stable `request_id`; `permission_resolved` reports current availability | Boundary is durable once correlation exists; legacy uncorrelated requests do not settle | #1450 implementation |
| `unreachable` | Explicit terminal reachability-exhausted event | Terminal event boundary | Durable and replayable; disconnected liveness alone never settles | #22 |
| `policy_required` | Dedicated durable policy-boundary event | Stable action/decision correlation and resolution event | Durable and replayable once an owner emits it; `context_critical` and warnings do not settle | Future policy-event owner |
| `contract_changed` | Explicit successor protocol/reason-set rejection while following `session_handoff` | Successor identity plus last predecessor boundary | Client-synthesized and ephemeral until session-pinned generations exist | #1460 and #1468 |
| `stopped` | Deliberate `session_state_changed(status=stopped)` | Session and transition event boundary | Durable and replayable, except a predecessor stop after handoff cannot beat compatible succession | agent-bridge |
| `ended` | Reserved for a retained deliberate-retirement tombstone | Session and terminal boundary | Gated: current `end` deletes the session and history, so attention wait must not claim replayability | Future terminal-retention owner |

Settlement is the earliest selected durable boundary after the supplied opaque
attention position. The position is distinct from a result position and carries
the logical delegate plus the observed lineage segment, session, event-log
continuity, and event boundary. Reissuing from the same position therefore
returns the same logical settlement even if current request availability or
session state has advanced. Exactly-once means deterministic logical
settlement, not exactly-once HTTP delivery.

A timeout is a non-settled bounded response carrying current identity and the
latest attention position. It is not an attention reason and does not assert a
terminal verdict.

Rules:

1. The subscriber chooses its attention-reason set; an interactive default may
   select all actionable reasons.
2. Settlement happens exactly once and carries the reason, logical delegate ID,
   current session ID, durable position, and any result/request/successor
   reference.
3. Recoverable daemon, frontend, SSH, Session Host, or ACP transport churn
   resumes inside the subscription and does not settle it.
4. Handoff carries the subscription to the successor when the selected contract
   remains compatible; otherwise it settles as `contract_changed`.
5. Observing an event does not itself advance a caller's durable cursor until
   the consumer acknowledges delivery.
6. A detached caller has no attention subscription. Later status and result
   reads must say so explicitly rather than implying a missed wake-up.
7. A queued steering operation is selected by its logical-message identity.
   When it later starts, the admission record gains the turn/current-session
   correlation that a waiter and bounded-result reader follow.

The current explicit implementation is HTTP protocol v10. Human CLI mode uses
the existing SSE stream as its only wait channel and probes the shared
cursor-neutral evaluator after rendered events are acknowledged. JSON mode uses
only the bounded attention request. The server scans durable evidence before
performing one bounded event-log wait; it never reads or advances a delivery
cursor.

The current-attention read (`GET /api/v1/sessions/{ref}/attention/current`,
`agent-bridge attention`) answers the other question -- what a session is
parked on now -- without waiting. Since HTTP protocol v42 each reason it
reports names its boundary: `since` (RFC 3339) and `position`, the opaque
attention position of the event behind the reason. For an owned session that is
the position settlement returns for the same boundary, so a caller can wait
from it for the next one; for a represented session it is a comparison key
only. An unchanged position is the same boundary. Positions compare only within
one target and change when the history behind them is rebuilt (an owned resync,
a represented alias merge). Both are `null` without a boundary event -- no
reason, a terminal status with no recorded transition, or a represented session
after a bridge restart (`availability: unknown_after_restart`) -- and a
represented boundary learned from a history replay keeps `since` with a `null`
position, since the replay renumbered it. A daemon older than v42 omits both
keys, so "unsupported" stays distinguishable from "no boundary".

## Target logical-message idempotency

The current represented-session inbox supports an `idempotency_key`, and exact
native follow-ups have the guarded turn-journal contract above. The ordinary
hosted-session prompt queue does not yet support a key. The current database index makes
that live-message key globally unique across the table. Repeating it with the
same session, sender, body, reply target, and kind returns the original message
(the response says `duplicate: true`); reusing it for different content or a
different session returns an `idempotency_conflict`.

The current live-message key is therefore a narrower transport record mechanism,
not yet the shared logical-message contract.

The target idempotency identity is:

```text
(logical delegate ID, sender identity, caller-supplied idempotency key)
```

Rules:

1. The key is opaque to the bridge and names one logical steering operation.
2. Repeating the same tuple with the same normalized operation and payload
   returns the original admission result.
3. Reusing the tuple with different semantic content is a conflict; it never
   creates a second turn.
4. The identity survives client retry, queueing, daemon restart, stop/resume,
   and successor handoff.
5. Handoff does not mint a new idempotency scope because the logical delegate
   remains the same.
6. The record is retained while the logical delegate remains addressable and
   for at least the negotiated compatibility/rollback window after retirement.
   #1460 owns the concrete retention and migration gate.
7. Every acknowledgement identifies whether the message started immediately or
   queued, plus its logical-message, queue, turn, and current-session identity
   when known.

## Current-to-target delta

| Target capability | Current foundation | Remaining owner |
|-------------------|--------------------|-----------------|
| Stable lifecycle/attention vocabulary | Session statuses, events, queues, cursors, handoff links | [#1449](https://github.com/ThomasMichon/copilot-extensions/issues/1449), completed by this baseline |
| Bounded accumulated result | `result` composes status, persisted turns, and opaque event-log positions for owned sessions, plus an explicitly reduced process-lifetime projection for represented sessions | [#1452](https://github.com/ThomasMichon/copilot-extensions/issues/1452) |
| Attention-oriented wait | Turn-settlement stream | [#1450](https://github.com/ThomasMichon/copilot-extensions/issues/1450) |
| Queue-first steering | Opt-in hosted queue and separate live inbox | [#1451](https://github.com/ThomasMichon/copilot-extensions/issues/1451) |
| Safe represented-session admission | Freshness, takeover fencing, inbox idempotency | [#1453](https://github.com/ThomasMichon/copilot-extensions/issues/1453) |
| Compact task-shaped facade | Existing individual CLI/API verbs | [#1506](https://github.com/ThomasMichon/copilot-extensions/issues/1506) |
| AHP projection | AHP convergence plan | [#1454](https://github.com/ThomasMichon/copilot-extensions/issues/1454) and [#1266](https://github.com/ThomasMichon/copilot-extensions/issues/1266) |
| Contract registration and mixed-version safety | Existing HTTP generation and compatibility tests | [#1460](https://github.com/ThomasMichon/copilot-extensions/issues/1460) and [#1468](https://github.com/ThomasMichon/copilot-extensions/issues/1468) |

## Compatibility posture

- This baseline changes no current command, endpoint, state writer, or default.
- Existing bridge session IDs and event cursors retain their current meanings.
- Most new semantics are additive and capability-gated until #1460's
  reader-first and mixed-version gates permit a writer.
- Rescoping live-message idempotency from one global key to
  `(logical delegate, sender, key)`, and carrying it across a successor, requires
  an explicit #1460-owned index/data migration and compatibility adapter. It is
  not a purely additive writer change.
- A session pins its selected contract for its lifetime; a successor negotiates
  and records its own compatible selection.
- AHP remains a separate upstream host contract and ACP remains a downstream
  agent contract. Both may carry this semantic model without being renamed or
  flattened into it.
- Reduced-fidelity targets report unsupported control or missing evidence
  explicitly instead of returning a success-shaped omission.
