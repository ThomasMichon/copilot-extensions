# agent-pull-requests CLI reference

`agent-pull-requests` is the canonical plugin for **author-side and cross-repo**
PR operations — supporting both tracked local worktrees (zero-argument defaults
and `<repo> pull-requests <verb>` front-door routing) and checkout-free
`--repo owner/repo` targets across GitHub, Gitea, and Azure DevOps.

## Status & migration from `agent-worktrees`

- `agent-pull-requests <verb>` (and `<repo> pull-requests <verb>`) is the
  canonical author-side PR surface.
- Legacy `agent-worktrees` PR verbs (`create-pr`, `pr-status`, `pr-watch`,
  `pr-merge`, `pr-ready`, `pr-nudge`, `pr-complete`, `pr-diff`, `pr-comment`,
  `pr-review`, `pr-abandon`, `pr-research`, `set-pr`, `pr <verb>`, and PR-mode
  `push-changes`) remain available as deprecated compatibility aliases emitting
  a one-line `stderr` notice (suppressed automatically on internal peer calls
  from `agent-pull-requests`).
- Top-level `-p` / `--project <name>` (or `AGENT_PULL_REQUESTS_PROJECT`) scopes
  worktree-bound calls to a registered project without changing the caller's
  working directory.
- Marketplace install deploys a real `~/.local/bin/agent-pull-requests`
  binstub backed by the plugin's own versioned runtime.

## Verb surface

Inside a tracked worktree, omit `--repo` / `--number` to act on the active
tracked PR (using the repo's configured provider binding — GitHub, Gitea, or
Azure DevOps). Supply `--repo <owner/repo>` (and `--number <n>`) for explicit
or checkout-free cross-repo targets. For Azure DevOps checkout-free targets,
canonical identity is `<Project>/<repo>` paired with a registered binding or
equivalent org `--api-base` (`https://dev.azure.com/<org>` or
`https://<org>.visualstudio.com`); with `--protocol azure-devops`, three-part
`<org>/<Project>/<repo>` inputs canonicalize to `<Project>/<repo>` plus
`https://dev.azure.com/<org>` (failing closed on conflicting `--api-base`),
ambiguous multi-project registrations require `-p <project>`, unmatched or
untrusted endpoints refuse ambient credentials fail-closed, and `create
--dry-run` / `merge --dry-run` verify credentials, required body sections, and
live merge eligibility before reporting `ok: true`. For target-qualified native
author operations and their optional delivered worker `--config`, see
[native author operations](author-operations.md). Native status, wait and merge
retain the selected Worktrees peer's policy and do not accept that author-only
configuration option.

```text
# Worktree-aware & cross-repo author workflow (also via `<repo> pull-requests <verb>`)
agent-pull-requests [-p <project>] create   [--title <t>] [--body <b> | --body-file <f>] [--draft] [--new] [--no-open] [--repo <owner/repo> --head <branch>] [--dry-run] [--key <k>] [--json]
agent-pull-requests [-p <project>] push     [--title <t>] [--dry-run] [--json]
agent-pull-requests [-p <project>] update   [--title <t>] [--body <b> | --body-file <f>] [--push] [--json]
agent-pull-requests [-p <project>] status   [--repo <owner/repo> --number <n>] [--all] [--no-live] [--direct] [--threads] [--resolve-threads] [--format table|json|jsonl] [--json]
agent-pull-requests [-p <project>] checks   [--repo <owner/repo> --number <n>] [--format table|json|jsonl] [--json]
agent-pull-requests [-p <project>] list     --repo <owner/repo> [--state open|closed|merged|all] [--limit <1..100>] [--format table|json|jsonl] [--json]
agent-pull-requests [-p <project>] wait     [--repo <owner/repo> --number <n>] [--until <list>] [--since <cursor>] [--interval <s>] [--timeout <s>] [--direct] [--json]
agent-pull-requests [-p <project>] cursor   [--repo <owner/repo> --number <n>]
agent-pull-requests [-p <project>] merge    [--repo <owner/repo> --number <n>] [--now] [--squash|--merge|--rebase] [--auto] [--delete-branch] [--key <k>] [--json]
agent-pull-requests [-p <project>] ready    [--repo <owner/repo> --number <n>] [--json]
agent-pull-requests [-p <project>] nudge    [--json]
agent-pull-requests [-p <project>] complete --worktrees-command <path> [--dry-run] [--json]
agent-pull-requests [-p <project>] diff     [--repo <owner/repo> --number <n>] [--json]
agent-pull-requests [-p <project>] threads  [--repo <owner/repo> --number <n>] [--json]
agent-pull-requests [-p <project>] comment  (--body <b> | --body-file <f>) [--repo <owner/repo> --number <n> --expected-head <sha> --operation-id <id>] [--json]
agent-pull-requests [-p <project>] review   (--approve | --request-changes | --comment) [--body <b>] [--json]
agent-pull-requests [-p <project>] abandon  --reason <r> [--confirm] [--json]
agent-pull-requests [-p <project>] set      [--url <u>] [--number <n>] [--state <s>] [--branch <b>] [--json]
agent-pull-requests [-p <project>] research --worktrees-command <path> [--repo <owner/repo>] [--json]
agent-pull-requests [-p <project>] bar      [args...]
agent-pull-requests [-p <project>] rounds   [args...]
agent-pull-requests attribution parse (--text <t> | --body-file <f>) [--json]
agent-pull-requests attribution sweep --repo <owner/repo> --worktrees-command <path> [--fleet] [--commands <f>] [--author <u>] [--owner-machine <m>] [--unattributed-only] [--match-patch-id] [--timeout <s>] [--overall-timeout <s>] [--max-output-bytes <n>] [--json]
agent-pull-requests attribution decode <token-or-marker> --worktrees-command <path> [--json]
```

For live provider research or local checkout reconciliation, pass the path
to the trusted `agent-worktrees` launcher. Standalone `subscriptions
resolve-config --json` shows local configuration, not live branch protection.

## Source attribution (`attribution`)

- `attribution parse` extracts `<!-- agent-worktrees:source ... -->` markers
  (`codename`, `root`, `enc`, `workflow`, or raw internal fields) locally with
  no external peer invocation.
- `attribution sweep` delegates to `<worktrees-command> pr-sweep` across the
  explicit process boundary, ranks each open PR's highest-confidence owner
  (decrypted `enc=` identity > active claim > local git worktree/ref >
  exact suffixed codename/session > tracked candidate > workflow automation;
  bare two-word codename collisions remain unpromoted), and supports
  `--owner-machine` and `--unattributed-only` filtering.
- `attribution decode` delegates `enc=` decryption to `<worktrees-command>
  identity-github decode`.

## Native `associations`

```text
agent-pull-requests associations [--worktree <id>] [--claimant-dir <abs-path>] [--live] --worktrees-command <attributable-command> [--json]
```

Surfaces a worktree's durable PR associations (`record.prs`) and claimed
cross-repo PR obligations (`kind: "pr"` claims) as primary work state through
the selected Worktrees owner without creating a second store or forge client.

- Resolves the claimant worktree via `get worktree-id` when `--worktree` is
  omitted, honoring `--claimant-dir <abs-path>` (with inherited `GIT_*`
  selectors stripped) for arbitrary-CWD operation.
- Negotiates `companion-pr-observations-v1` (`--pr-associations`) from
  `worktree-status-bundle` first; old or rolled-back runtimes refuse cleanly
  before invoking `--pr-associations`.
- Emits the version-1 `agent-pull-requests.pr-associations` envelope separating
  tracked `associations` from claimed cross-repo `pr_claims` (preserving
  `ResourceClaim` metadata including `created_at`, `claim_nonce`,
  `handoff_bundle`, `metadata_opaque`, and `producer`; `held` uses plain claim
  state for ordinary claims and conservatively fails closed to `true` whenever
  `metadata_opaque` or `producer` is present because `facts.claims` does not
  project Worktrees' authoritative producer subject-binding settlement).
- With `--live`, enriches bound tracked associations via deduplicated on-demand
  native `pr-watch snapshot` calls through the same Worktrees runtime, verifying
  provider identity and reporting any per-entry failure honestly (`live_complete:
  false`, exit 1) without inventing stale state as live.

## Native `diff`

```text
agent-pull-requests diff --repo <registered-target> --number <positive-number> --worktrees-command <attributable-command> [--json]
```

Reads a unified diff through the selected Worktrees `pr-watch diff` owner,
without a claimant worktree or target checkout. The named target supplies
provider, endpoint and account; managed execution retains same-cell peer
selection. This native-only command has no default forge route, credential
or endpoint override, workspace allocation, mutation or automatic retry.

The complete `agent-worktrees.pr-diff-read` version-1 report is emitted in
both modes, including valid failures. Exit 0 requires owner exit 0,
`supported: true` and no report error. Extra frontend diagnostics go to
stderr; when no valid report exists, JSON mode reports a frontend error
with the requested repo/number instead of an invented empty diff.

Completeness and candidate freshness are independent of acquisition.
The existing provider primitive yields null completeness on success,
false on error/unsupported acquisition and no base/head identity.
The frontend preserves true/false/null completeness and additive evidence
in any valid report. Empty text is not proof of no changes, and exit 0
is not a candidate-bound review artifact or write authority. Azure DevOps
explicitly reports unified diff unsupported; its generation/source workspace
contract remains separate. GitHub honors the configured endpoint, retaining
ambient/default host selection only when none is configured. No diff is
persisted in a watch cache or journal. Unsupported old/rolled-back runtimes
fail explicitly without another invocation.
Malformed configured GitHub endpoints refuse, and supplied selected tokens
override public/Enterprise aliases. Explicit capture preserves CRLF/bare CR
and rejects invalid UTF-8; tracked diff normalization remains unchanged.

## Native `threads`

```text
agent-pull-requests threads --repo <registered-target> --number <positive-number> --worktrees-command <attributable-command> [--json]
```

Reads discussion bodies on demand through the selected Worktrees
`pr-watch threads` owner. The named target's binding supplies provider,
endpoint and account; neither a claimant worktree nor a target checkout is
required. Managed execution uses the existing same-cell peer selection.
There is no default GitHub route, token/endpoint override, resolution,
reply, mutation or automatic retry.

A valid `agent-worktrees.pr-threads` version-1 report is emitted in full in
both output modes, including valid failure reports. Exit 0 requires a
successful owner invocation, `supported: true` and no report error; other
outcomes exit nonzero. Additional frontend diagnostics go to stderr.
Without a valid report, `--json` emits a frontend error with the requested
repo/number; plain mode reports the error on stderr.

Completeness and candidate freshness are independent of exit success.
Preserve `complete: false` or null and any `candidate_changed` or native
revision fields. An empty list or exit 0 does not prove complete/current
evidence or authorize a write. Provider-specific IDs, bodies and iteration
context remain unmodified; no body is added to a persistent watch cache.
An incompatible or rolled-back runtime yields an explicit error without
fallback or another invocation.

## Source report facade

Selected ADO resolution is a separate
[native author operation](author-operations.md#selected-native-thread-resolution).
Neither `threads` nor the report facade below mutates discussions.

The optional [existing-owner report API](watch-gateway.md#optional-existing-owner-report-reads)
has a source embedding facade:

```text
report capabilities
report threads --request <bounded-json-file-or-stdin-dash>
report diff --request <bounded-json-file-or-stdin-dash>
```

Invoke `agent_pull_requests.__main__.main(argv, report_host=client)` from the
actual embedding with its selected `ReportClient`. Read JSON contains only
`number` and `budget_seconds`. It discovers the contract before reading and
emits the whole validated exchange. Exit 0 requires owner exit 0, supported
acquisition and no report error. Without a host it returns unavailable; it
does not discover an ambient Gateway, executable, credential or account.
This is not an ordinary installed HTTP client migration. Existing native
`threads`/`diff`, workspace and watch syntax remain unchanged.
An explicitly injected [v2 client](report-bounded.md) can negotiate a larger
bounded response without changing request JSON, CLI flags or the default host.

## `status`

```text
agent-pull-requests status --repo <owner/repo> --number <n> [--json]
```

Reads one GitHub pull request and reports:

- PR state
- mergeable state
- review decision
- draft bit
- title and URL

## `create`

For a tracked local source, native `create` uses the Worktrees owner's
read-only `attribution-prepare` operation before pushing. The PR client
still publishes through its configured provider. Supply the description
without a source marker. Public codename mode never falls back to private
fields. Disabled attribution and unmanaged default-mode checkouts do not
require that peer.

For closed systems using `pr.source_attribution: true`, the opening body
must carry a plaintext worktree, machine and opening commit, plus session
when available. Native private creation requires a matching registered
destination, positive repository privacy evidence from GitHub or Gitea,
uniquely tracked source and verified checkout head; `--no-attribution` is not a
substitute. A reused PR keeps its original marker. If the source cannot be
verified, reconcile through its owner or use the explicitly bound
`--worktrees-command` route, including for delegated `--head` creation.
Never infer the source from branch text or copy raw markers across hosts.
Native `create --dry-run` checks the same source policy and reports
`source_attribution_ok` without returning the marker or publishing.
Push-only (`--no-open`) previews and completed keyed replays skip that check.
Worktrees-backed Gitea description updates use the verified base repository's
visibility to preserve a permitted opening marker, not the editor's identity
or a fork's visibility. A visibility change during the edit requires reconciliation.
Only a standalone Markdown HTML comment counts. Quoted and fenced examples
are not ownership evidence. Close open code fences and HTML comments before
submitting a description so the appended marker remains readable.

```text
agent-pull-requests create --repo <owner/repo> --head <branch> [--base <branch>] --title <t> [--body <b>] [--draft] [--claimant-dir <abs-path>] [--json]
```

Opens a pull request via `gh pr create --repo <owner/repo> --head <branch> ...`.
`--head` must already be pushed to the target repo (or a fork per `gh`'s
`<user>:<branch>` syntax); no local checkout is created or required. `--base`
defaults to the repo's default branch when omitted. Returns the created PR's
repo/number/url (parsed from `gh`'s printed PR URL).

**Requires a claimant worktree.** Run this from the agent-worktrees worktree
responsible for the work, or pass `--claimant-dir <abs-path>` pointing at that
tracked worktree when invoking from an arbitrary working directory -- refuses
with exit 2 rather than silently opening an unowned PR when neither CWD nor
`--claimant-dir` traces to a tracked worktree. On success, auto-journals a
`pr`-kind claim onto that worktree (`agent-worktrees claims add pr`) so
`finalize` knows the cross-repo work is still outstanding; the result carries
`claimed_by` (the worktree id) on success, or `claim_warning` when the
journal step itself failed (the PR was still created -- that failure is
never fatal to the create). With `--worktrees-command`, `--claimant-dir`
executes the native Worktrees capability probe and `pr-create` inside that
validated directory with inherited `GIT_*` repository selectors stripped and
relative caller paths (`--body-file`, `--source-workspace`, `--config`)
anchored against the invoking directory first.

## `merge`

```text
agent-pull-requests merge --repo <owner/repo> --number <n> [--squash|--merge|--rebase] [--auto] [--delete-branch] [--json]
agent-pull-requests merge --repo <registered-target> --number <n> --worktrees-command <Worktrees command> [--consent] [--dry-run] [--claimant-dir <abs-path>] [--json]
```

Merges an existing pull request via `gh pr merge` on the legacy route, or
delegates to the selected Worktrees `pr-merge` owner when `--worktrees-command`
is passed.

- On the legacy GitHub route (without `--worktrees-command`), defaults to
  `--squash`; `--auto` enables auto-merge instead of merging immediately;
  `--delete-branch` removes the head branch after a successful merge. Passing
  native-only flags (`--claimant-dir`, `--consent`, or `--dry-run`) without
  `--worktrees-command` refuses with exit 2.
- On the native route (with `--worktrees-command`), the target repository's
  policy controls merge method and branch deletion (so `--squash`, `--merge`,
  `--rebase`, `--auto`, and `--delete-branch` are rejected). By default native
  `merge` invokes `pr-merge <repo> <number> --now --json` for direct
  `pr-self-merge` targets; passing `--consent` omits `--now` so consent-label
  (Gitea) and auto-complete (Azure DevOps) targets can apply merge consent
  without direct self-merge; passing `--dry-run` previews eligibility and the
  planned action without mutating the PR. `--claimant-dir` resolves claimant
  custody from an arbitrary working directory.

## `wait`

```text
agent-pull-requests wait --repo <owner/repo> --number <n> [--interval <s>] [--timeout <s>] [--direct] [--json]
```

Polls `status` (default 30s base interval, backing off to 45s and 60s while the
observed cursor is unchanged and resetting to the base interval on any cursor
change; 600s timeout) until the pull request
reaches a terminal state (`MERGED` or `CLOSED`). Exit codes: `0` merged,
`1` closed without merging (or a status error), `3` timed out while still
open. Pass `--direct` to bypass the federated master cache and poll the forge
directly.

When a federated master (`master.json`) is unreachable, times out, or returns
`503` / availability errors, concretely bound author-side CLI verbs (`create`,
`status`, `wait`, `update`, `ready`, `nudge`, `comment`, `threads`,
`resolve-thread`, `merge`, `abandon`) and local on-demand single-PR `WatchDaemon`
polling reuse a single master client with bounded outage backoff and fall back
directly to the forge. Security and integrity errors (such as identity mismatch
or invalid responses) and unbound targets without local or explicit provider
configuration continue to fail closed.

## `watch subscribe`, `watch health`, `watch status`, `watch unsubscribe`

```text
agent-pull-requests watch subscribe --repo <owner/repo> --number <n> --subscriber-id <id> [--until <transition>] [--timeout <seconds>] [--acknowledged-notifications] [--notify-timeout <seconds>] [--notify-context caller|legacy] [--json] --notify-argv <argv...>
agent-pull-requests watch health [--json]
agent-pull-requests watch status [--json]
agent-pull-requests watch unsubscribe --repo <owner/repo> --number <n> --subscriber-id <id> [--registration-id <generation>] [--json]
```

`watch subscribe` boots the existing shared watch owner when needed and returns
immediately. Repeated `--until` selects `merged`, `closed`, `review_changed`,
`mergeable_changed`, or `checks_changed` (default: merged and closed).
An already-terminal first snapshot fires immediately. `--timeout` is optional,
finite and positive; expiration also fires during provider outages.

`--acknowledged-notifications` negotiates `acknowledged_notifications/v1` from
health before registration. A successful opted-in registration returns
`registered: true`, `notification_protocol` and `registration_id`. Missing
capability or invalid options return an error/nonzero CLI exit; no legacy
subscription is silently created in their place. Without opt-in, existing
`{"registered": true}` and best-effort notification behavior remain unchanged.
`--notify-timeout` requires opt-in and accepts a finite positive number no
greater than 30 (default: 30 seconds).

### Generic consumer wire contract

An acknowledged registration must echo `notification_protocol` and a nonempty
`registration_id`. If an owner rolls over to a legacy build between capability
probe and registration, the CLI reports `ambiguous_registration` and fails.
The subscription may exist: reconcile it by its target and subscriber identity
before retry or process fallback. It is not reported as acknowledged success,
and the CLI does not blindly cancel a potentially newer registration.

Discover the owner's attributable endpoint using its existing installation
boundary and authenticated coalescing control protocol. Send `health` first;
only a response whose `capabilities` includes `acknowledged_notifications/v1`
supports the following `register` payload:

```json
{
  "repo": "example/project",
  "number": 42,
  "subscriber_id": "consumer-1",
  "until": ["merged", "closed"],
  "timeout": 600,
  "notification_protocol": "acknowledged_notifications/v1",
  "notify": {"argv": ["consumer-callback", "--consumer-generation", "generation-1"], "timeout": 10}
}
```

Use a real attributable executable path in `argv`. The list is executed directly,
without a shell. Unknown opted-in notify options, empty/malformed argv, bool/string
numeric inputs and nonfinite timeouts are rejected. Do not persist secrets in
argv. The consumer must handle ambiguous registration failures by reconciling
its exact registration rather than arming two wait owners.

`--notify-context caller|legacy` selects callback working-directory semantics
(default: `legacy` while provider support is released separately from enabling
caller defaults). With `--notify-context caller` and a nonempty callback `argv`,
the CLI captures the invoking process's absolute cwd once before registration,
rejects conflicting structured `notify.cwd` values from `--notify-stdin`,
negotiates `subscriber_cwd/v1` from `health`, sends `legacy_callback_cwd/v1`
(non-acknowledged) or `acknowledged_notifications/v1` (acknowledged) with
`notify.cwd`, and strictly validates the response echo
(`callback_context_protocol: "subscriber_cwd/v1"` and exact `callback_cwd`),
reporting `ambiguous_registration` without retrying or falling back on missing
or mismatched echoes. Empty/no-callback registrations do not acquire a cwd
requirement. `--notify-context legacy` omits cwd and sends no callback-context
protocol; use it only when the callback is genuinely cwd-independent (supply
absolute executable and callback script/file paths; an absolute executable does
not resolve a relative script argument).

The callback reads one JSON object from stdin, with:

- `repo`, `number`, `subscriber_id`, `transitions`, `timed_out` (legacy fields).
- `pr_state`, `merged`, `review_decision`, `mergeable`, `checks_state` when a
  snapshot exists (a timeout during provider outage need not have one).
- `notification_protocol: "acknowledged_notifications/v1"`, stable `event_id`,
  and the registration's `registration_id` (opted-in only).

Persist the consumer's idempotent effect for this event/registration before
exiting **0**. Any nonzero exit, launch exception or timeout is a delivery
failure, not an acknowledgement. Stdout/stderr are discarded, not an ACK
channel. Delivery is at-least-once: replay after remote commit/local ACK loss
is expected; subprocess execution itself is not exactly-once.

The owner persists the identical payload before calling the consumer and
retains it through restart/crash. Failures retry after 1, 2, 4, 8, 16, 32, then
60 seconds indefinitely (no automatic exhaustion). Subscribers remain
independent even on the same PR. Pending callbacks recover before ordinary
polling; callback execution never holds the persistence lock.
For native subscriptions, a selected merged/closed result from the admission
read is persisted as a pending event before registration succeeds. Delivery
does not depend on another provider read; repeated continuous registration
preserves the existing generation and any older pending payload.

`watch status` includes `pending_deliveries`, with identity, failed `attempts`,
`next_attempt` (Unix seconds), and sanitized `last_error` codes
(`callback_nonzero`, `callback_timeout`, `callback_error`). No callback argv or
raw exception/output is exposed there.
Status/health also report `persistence_error: "state_write_failed"` during
state-write outages; successful persistence clears it. A failed state write
cannot acknowledge a remotely committed callback.

`unregister` accepts `repo`, `number`, `subscriber_id`, and optional
`registration_id`; a generation mismatch returns `unregistered: false`.
Cancellation/replacement removes pending delivery but cannot undo an in-flight
callback's side effects. Old callbacks cannot acknowledge a newer registration.
State remains in the existing `watch-subscriptions.json`; malformed opted-in
records stop startup with an explicit sanitized error and are not discarded.
Legacy persisted records still load. Do not downgrade until opted-in
registrations have acknowledged or been explicitly cancelled.
The [internal transition receiver](../README.md#governed-watch-state-groundwork-internal)
also refuses startup, self-boot and restart when transition evidence is
present; it cannot yet recover or activate a migrated state root. No CLI
verb publishes that evidence or enables migration.

For shutdown/restart boundaries, durability, and recovery detail, see
[the owning README](../README.md#acknowledged-watch-callbacks-opt-in).

## Shared implementation details

1. GitHub-only on the default route (other providers use `--worktrees-command`).
2. All default GitHub verbs shell out via
   `agent-worktrees repos gh --require-account <owner/repo> -- ...`, verifying
   `agent_worktrees/repos-gh-v1.json` (`contract: "agent-worktrees.repos-gh"`,
   `version: 1`, capability `"require-account"`) in the exact immutable
   `agent-worktrees` runtime slot to be executed before launching.
3. Legacy `agent-worktrees` runtimes lacking that descriptor, unmapped or
   unverified GitHub accounts, and any `"using ambient auth"` diagnostic are
   refused rather than falling back to ambient authentication.
4. Claim-identity resolution (`get worktree-id`) and claim journaling
   (`claims add pr`) route through the same-cell governed `agent-worktrees`
   peer prefix when running in a governed installation cell, and accept
   `--claimant-dir <abs-path>` for arbitrary-CWD `create`.

## Not implemented yet

- other direct forge adapters beyond the existing attributed Worktrees/native
  route described in [native author operations](author-operations.md)
- worktree-tracking integration (`set-pr`, active-PR selection, reconcile)

Those remain later parity/migration slices, kept separate so this plugin's
standalone shape stays independent of `agent-worktrees`' own worktree-bound
PR flows.
# Native foreground retirement

Legacy `serve` and the reserved passive watch entry retain their original
daemon admission and singleton/writer custody until accepted handlers, polling
and delivery work actually settle. Shutdown first closes intake successfully;
a failed close is unknown even with zero counted handlers. Bounded lower-level
close APIs still raise on timeout, but the foreground owner retries settlement
and reports the first failure only after releasing settled custody. Repeated
interrupts do not abandon workers, replay requests, expire production ownership
or authorize replacement. Partial startup follows the same retirement path.
## Workspace source frontdoor

`workspace` uses the [existing-owner tool façade](workspace-tools.md). It accepts
strict bounded JSON requests; operational methods require an actual Python host
binding and never load one from flags, files or environment. Unbound discovery
is passive, and unavailable execution does not bootstrap or change backend.
Existing commands retain their original semantics.
