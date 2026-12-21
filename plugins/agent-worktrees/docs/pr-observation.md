# Repository-configured PR observation

`pr-watch` and `pr-status` use the same provider read and normalized gate
evidence. Azure DevOps observations include current reviewer votes, native vote
events, source-push/iteration evidence, discussion resolution, policy evaluations
and bounded build diagnostics. Callers do not construct forge requests or
acquire credentials themselves.

The separately selected [finite review-evidence exporter](pr-review-evidence.md)
provides the source-only acquisition seam for the successor PR workspace
contract. It reuses this reader and credential owner, not the watch daemon or
a second HTTP implementation.

## Read and wait

An explicitly selected, GitHub.com-only
[snapshot-batch operation](pr-snapshot-batches.md) can acquire up to ten
already-selected PRs through bounded GraphQL queries. It is an optional,
provider-first capability in the existing inventory descriptor; no scalar
default or observer selection changes.

Use the exact agent-worktrees command selected for the caller:

```text
pr-watch snapshot Project/repository 7 --json
pr-watch status Project/repository 7 --json
pr-status --repo Project/repository --pr 7 --json
pr-watch threads Project/repository 7 --json
pr-watch diff Project/repository 7 --json
pr-status --repo Project/repository --pr 7 --threads --json
pr-watch cursor Project/repository 7
pr-watch wait Project/repository 7 --since <cursor> --until any --timeout 600 --json
```

`snapshot` and `status` are one-shot reads, not another polling program. Their
`agent-worktrees.pr-snapshot` version-1 envelope identifies the provider,
endpoint, repository, PR and head, and carries the same `observation` that the
tracked `pr-status` live block and foreground wait report.
The additive `endpoint` is the authority captured by the actual provider
fetch, separate from the configured `api_base`. In particular, an ordinary
GitHub read with empty `api_base` can select an ambient host, while a selected
credential source pins its own supported host and does not inherit that
ambient selection. Gitea and ADO use the fetch's normalized API input.
Formatting never reselects the host from the later environment or unnormalized
configuration. An empty or absent `endpoint` is unknown, not evidence of the
public host. This field needs no extra provider request and supplies no action
authority.
The one-shot envelope additionally carries `base_sha`: the target-tip object
ID returned by the same native PR read, not the merge base or synthetic merge
commit. GitHub/Gitea use `base.sha`; native and legacy ADO use
`lastMergeTargetCommit.commitId`. Missing or malformed target evidence is the
empty string, never a branch name, cached local ref or invented object ID.
No extra provider request is made. This is observation evidence, not an atomic
multi-page forge snapshot or action authorization.

This is additive version-1 JSON. Older consumers may ignore it; newer consumers
against prior providers must treat an absent field as unknown. A consumer that
needs an exact head/target candidate must require both full object IDs in the
correct admitted scope rather than substitute `base_ref`. Existing watch
cursors, transition criteria and merge policy are unchanged; exporting this
field does not silently add a target-movement transition.

The optional `reviews_complete` reports review-page coverage. Gitea captures
`X-Total-Count` through the existing curl response owner, within the unchanged
capture budget. That count includes raw rows before other users' pending drafts
are filtered. Empty intermediate pages and server-clamped short pages therefore
do not establish exhaustion.

When the first count is available and remains unchanged, traversal completes
after acquiring that many distinct rows or reaching the count's conservative
last-page bound: a positive raw page size cannot put a row after page N for
N raw rows. Filtered empty pages are traversed within the existing request
budget and a 64-page ceiling; reaching a bound fails rather than certifying
partial history. A changed/lost count, contradictory rows, malformed,
oversized or overlapping pages also fail. Normal fully visible histories can
finish without an extra empty-page request.

Missing metadata on the first response leaves coverage unknown (`null`),
including prior executable/transport forms; an empty body never upgrades it.
Valid team-only review requests retain their request state without inventing an
individual reviewer. This is not atomic multi-page evidence, a submitted verdict,
reviewer-specific completeness or permission to act. The additive `updated_at`
retains the PR mutation timestamp from the same PR object; it does not identify
the actor or kind of mutation. Count capture adds no separate provider request,
and older version-1 consumers may ignore the additive fields.

The provider semantics follow Gitea's
[raw review count](https://github.com/go-gitea/gitea/blob/894a971fab2c93f7018d0bc8139b1e25ec59be96/routers/api/v1/repo/pull_review.go),
[post-pagination draft filtering](https://github.com/go-gitea/gitea/blob/894a971fab2c93f7018d0bc8139b1e25ec59be96/services/convert/pull_review.go)
and [page normalization](https://github.com/go-gitea/gitea/blob/894a971fab2c93f7018d0bc8139b1e25ec59be96/routers/api/v1/utils/page.go).
These describe the API contract, not qualification of an arbitrary server or
curl binary. An older curl that supplies no usable count leaves it unknown.

On-demand `threads` reads return discussion bodies, stable comment identities and
comparison-round context; persisted watch snapshots contain metadata only.
Each readable thread also reports a reply fingerprint or an explicit
`reply_error` when stricter mutation evidence is unavailable.
A push during a discussion read is reported as `candidate_changed`, not used to
erase older-round feedback. An explicit target status cannot mix tracked-worktree
options or resolve threads.

On-demand `diff` requires an explicit repository and positive PR number,
and calls the existing provider primitive without tracked reconciliation.
Its `agent-worktrees.pr-diff-read` version-1 report carries repo, PR, provider,
supported, diff text, error and completeness. The current primitive supplies
no candidate identity or completeness proof: success has `complete: null`,
error or unsupported acquisition has `complete: false`. Exit 0 requires
supported acquisition without a report error, not complete/current review
evidence. Azure DevOps explicitly reports unified diff unsupported. GitHub
honors configured `api_base` for diff reads, retaining ordinary ambient/default
host selection only when it is absent. Tracked `pr-diff` keeps its worktree
selection, reconciliation, existing JSON shape and output semantics; its GitHub
provider now honors that same configured endpoint. No diff is persisted in
watch snapshots, and review workspace generations remain a separate contract.
Malformed provider results become failed reports; unexpected exceptions expose
only their class, not potentially sensitive exception text. Normal provider
result errors retain their existing meaning.
Explicit diff capture preserves CRLF and bare CR by decoding raw output as
strict UTF-8; invalid UTF-8 fails. The tracked provider default retains its
original text normalization. A malformed configured GitHub endpoint refuses
before invoking `gh`, and supplied tokens override all public/Enterprise token
aliases rather than inheriting another account's material.

Tracked status remains available; `--no-live` deliberately skips live evidence.
A failed provider read is a visible `live_error`, not an empty live success.
For `pr-watch wait`, `snapshot`, and `status` with `--json`, exit 3 reports
`ok: false`, `error`, `error_kind`, and `transient`. Gitea distinguishes
`no_token_configured`, `token_command_failed`, `transport_failure`, and
`response_parse_failure`. Command and transport failures may also report
`exit_code` and a bounded, redacted `stderr` tail. Redaction masks the rest
of a line after a secret-field assignment. Gitea review reads retain curl
diagnostics if the final retry fails at the transport layer. Invalid arguments
report `invalid_argument` with exit 2. A wait that times out after a failed final
poll still exits 124 and includes that failure in `poll_error`. Explicit
`pr-status --repo ... --pr ... --json` uses the same one-shot error output;
tracked status includes the provider fields alongside `live_error`.
For polling with a configured token command, Azure DevOps refreshes the
binding on each poll. Other providers retry a transient command failure on
the next poll and reuse the first successful token for that wait.

One-shot reads do not acquire durable responsibility and can run in the shared
owner's non-checkout process context. An explicit target resolves through its
registered control-plane configuration; no project or target is guessed.
Within one `snapshot`, `status`, `threads` or `diff` command, configuration loads share
control-plane PR discovery and committed configuration reads. Each invocation
starts a fresh acquisition scope, even inside a resident configuration cache.
Credentials and provider responses are not cached by that scope. Cursor and
polling-wait dispatch are unchanged; reduced discovery work does not guarantee
a successful read within a caller's deadline.
Canonical explicit `pr-watch snapshot/status/threads/diff <repo> <number>` calls
without a project override enter that same handler before loading the root
lifecycle command surface. Explicit-project calls retain the ordinary front
door and skip only the unrelated deferred command cluster for these reads.
Implicit targets, aliases, cursor, waits, remediation and subscription commands
retain their existing dispatch. No credential, provider response or target policy
is omitted, and the caller's timeout and honest incomplete/error outcomes remain
unchanged. Startup work reduction is not installed or tail-latency qualification.
The CLI front door admits `pr-watch snapshot/status/threads/diff` and explicit
`pr-status --repo ... --pr ...` in that context; tracked status, durable waits
and publication retain their project/worktree requirements.
The owner's internal `pr-watch deliver` callback also runs from its neutral
runtime directory, retaining its protocol, peer and durable-admission fences.
Generated callbacks use a kernel-validated contained worker whose Bridge peers
remain in the outer owner's cleanup scope. Standalone delivery supervises that
same worker through the canonical bounded process helper.
Ordinary waits retain their claimant requirement. A venue author using an
adopted anchor can explicitly select a finite `wait --foreground-only` instead:
the process is caller-owned, an unlimited timeout is refused, and no durable
watch/PR obligation is acquired. This is not a replacement for host-owned
until-closure stewardship.

The additive `observation` includes separate votes, approval events, discussions,
policies, required gates, completeness/errors and repository guidance.
`agent_actionable`, `pending`, `human_required` and `unknown` identify what
remains. `ready_for_human` requires complete evidence and no remaining
non-human work except a configured composite gate waiting solely on known
human prerequisites. `all_required_satisfied` is a different predicate.
Unknown resolution, unreadable policy evidence, drafts and holds prevent a
human-ready checkpoint.

Native vote events may identify a reviewer directly through
`CodeReviewVotedByTfId` or through `CodeReviewVotedByIdentity` and the thread's
identity table. Both forms retain the native event timestamp; missing references
or conflicting identities remain unknown.

An unexpired native approval bound to the current source head may retain the
merge candidate recorded by that evaluation when the target branch later moves.
Its build must match that recorded candidate, the current candidate, or the
source head. Wrong-source, expired, unevaluated and unrelated build evidence
cannot establish a current pass.

Merge consent is separate. A native auto-completion request may already be
armed while policies are pending. This does not establish `clear_to_merge`:
when native gate evidence is available, that flag additionally requires every
required gate to be satisfied.
Direct-merge reports retain operation-specific review assessment and additionally
require the native gates before claiming `ready_for_direct_merge` or eligibility.
An armed consent request is not equivalent to either readiness predicate.

## Related-repository configuration

Keep repository requirements in its existing related definition:

```yaml
related:
  example:
    pr:
      enabled: true
      required: true
      provider: azure-devops
      repository: Project/repository
      api_base: https://dev.azure.com/example
      branch_update_strategy: merge
      observation:
        features:
          reviews: true
          comments: true
          policies: true
          builds: true
        requirements:
          minimum_approvals: 1
          non_author: true
          approval_after_push: true
          required_reviewers: true
          resolved_comments: true
          no_blocking_votes: true
        policy_rules:
          - context_name: human-confirmation
            kind: human
          - name: Composite compliance
            kind: composite
        guidance: |
          Fix author-actionable feedback and validation failures.
          Never manufacture a human approval or attestation.
```

An explicit `repository` binding allows PR observation without a local target
checkout. The related entry must supply its own provider and hosting endpoint;
an ambiguous target is refused. No caller checkout, credential binding or
default branch is invented. Already-resolved target machine configuration
retains precedence. Existing repository/related/knowledge/machine overlays keep
their normal authority and merge rules.
An anchorless machine `repos.<name>.pr` declaration is retained for these reads
and layered over that name's related policy. It does not register a managed
checkout, and a retargeted machine declaration cannot revive the old related
endpoint or credential selection.

Relationship metadata still uses whole-entry precedence, but omitting `pr` in
a higher related entry preserves the lower PR defaults. An explicitly supplied
`pr` value replaces the lower related PR block; an empty block clears it and
an explicit disablement remains authoritative. Provider, endpoint and credential
fields are never pieced together across an explicit related-entry retarget.
The same omission rule applies to repository marketplace overlays.

An absent observation block selects the ADO driver's defaults above. An explicit
`enabled: false` opts into metadata-only legacy reads; it is not native
merge-policy proof. Other provider defaults are unchanged.
Features control additional reads; disabling a read does not turn an applicable
requirement into a passed gate. Set requirements deliberately and retain native
policy evidence. Native required policies are never disabled by this block.

### Renewable observation credentials

An explicitly selected `snapshot <repo> <number> --config <file>
--credential-command <JSON-argv>` resolves its target through the same bounded
selected-file binding owner as repository inventory. No local anchor, project,
registry or layered configuration is needed for this form. The file must contain
one matching `repos.<name>.pr` provider/repository binding; relative paths retain
their caller-directory meaning. Unavailable paths return a sanitized selection
error, not a traceback. Gitea and Azure DevOps
also require their explicit endpoint. GitHub retains its supported public
default when the endpoint is omitted. Invalid or ambiguous selection refuses
before credential acquisition. Ordinary reads without this explicit typed-source
form retain their existing layered configuration behavior.

The existing inventory contract declares this additive support as
`snapshot_explicit_binding` version 1 (`scope: selected-file`,
`local_checkout: not-required`). Older readers lacking that declaration must
not be assumed checkout-free; no CLI option is added or retired.

The native Python observation boundary (`pr_watch.build_fetch` and
`pr_observation.configured_snapshot`) accepts an optional `credential_source`.
It is a zero-argument callable returning typed material with `token`,
`expires_at` (Unix seconds), and a `forge` binding containing `provider`,
`api_base`, `repository`, `permission`, and `authentication`. These are
structural protocols in `providers.observation_credentials`, compatible with
the existing Fleet credential material without importing Fleet into Worktrees.
Issuance, actual provider downscoping, recipient verification and exchange ACK
remain the credential provider's responsibility; matching labels here are not
proof of those operations.

Selected-source mode supports GitHub and native ADO observation only. It
requires exact provider, effective API endpoint, repository and `observe`
permission, a nonempty unexpired token, and compatible authentication.
GitHub uses `bearer`, with `https://api.github.com` for the public host,
`https://api.<tenant>.ghe.com` for a tenancy host, or
`https://<host>/api/v3` for an Enterprise Server host. The default HTTPS
port `:443` is omitted from the effective API authority. The HTTP-only
`github.localhost` development host is refused before acquisition.
Every selected-source GitHub request carries the validated absolute HTTPS
endpoint, bypassing an inherited CLI `api_host` routing override.
The selected source ignores ambient `GH_HOST` when no host is configured.
ADO matches the configured
organization endpoint without a trailing slash and preserves `basic` (PAT)
versus `bearer`; bearer material is never encoded as a PAT.

Acquisition occurs immediately before **each** native command or HTTP request,
including review/check-run and ADO continuation pages, not once per snapshot
or polling cycle. GitHub check-run pagination is caller-owned in this mode,
so `gh --paginate` cannot reuse one credential for later pages. No token enters
command arguments or snapshot state. Source failures and expired material abort
the complete observation as retryable loss; binding errors refuse the read.
Provider authorization loss likewise stops later reads. There is no cached
credential or fallback to configured account/token commands, inherited tokens
or an ambient CLI login. An explicit token conflicts with a selected source.
Disabled native ADO observation cannot fall back to the legacy `az` path.

Without this keyword, explicit string tokens, command-backed configuration and
ordinary ambient CLI authentication retain their existing behavior. Publication
and mutation interfaces do not accept renewable observation sources. This is
not an activated observation service.

An embedding service can cross the native process boundary explicitly:

```text
pr-watch snapshot Project/repository 7 --json --credential-command <JSON-argv>
```

`JSON-argv` is trusted, non-secret configuration: a nonempty array beginning
with an absolute existing executable/interpreter, followed by its exact
arguments. It is limited to 64 entries and 16 KiB. Use the attributable
interpreter/command prefix, never a PATH lookup or shell expression; implicit
`.cmd`/`.bat` executables are refused. Do not
put tokens/private keys in those arguments or accept the command from a remote
registration. This snapshot-only option conflicts with `--token`; it is not a
mutation or durable-wait credential override.

Typed snapshots can additionally select `--max-credential-requests N` with
`N` in `1..64`. The credential-command owner counts each acquisition attempt
before invoking the helper, including failed attempts, and refuses an excess
attempt without launching it. The limit requires `--credential-command`;
ordinary account/token snapshots and omitted-option defaults are unchanged.
The cap belongs to that synchronous native invocation, not a durable run or
permission to retry an unknown result. Existing deadlines, capture budgets
and cleanup custody still apply.

The existing passive `pr-watch inventory --contract --json` response
additively advertises `snapshot_credential_budget` with `version: 1`,
`option: "--max-credential-requests"` and `maximum: 64`. Version-1 readers
ignore this optional property. A consumer requiring the lower limit must
confirm that capability from the selected executing native generation before
emitting the option; absent/malformed support is unavailable for that
requirement, never permission to replay without the limit. No old syntax is
deprecated. This limits **credential acquisitions**, not physical HTTP sends:
transport-internal redirects/retries and external custodian work still need
their own qualified bounds under the caller's original shared allowance.
The declaration neither verifies credentials nor grants live effects.

Native `inventory` also accepts an optional `--page-size N` in `1..50`.
Omission retains 50, including for existing callers. Rich PR descriptions can
make a 50-member page exceed the unchanged 1 MiB response bound; selecting a
smaller page reduces the requested response without increasing capture limits.
The same value selects GitHub's `per_page` and Gitea's `limit`. An oversized
page or a server exceeding the requested count remains a failed read; earlier
accepted pages remain partial.
Page, pull and deadline limits are unchanged: smaller pages do not grant more
requests. A short nonempty page alone never proves a complete inventory.
Legacy GitHub and Gitea reads need a later empty page. GitHub `direct-v1`
inventory also accepts terminal pagination evidence from the final HTTP
response: no `Link` header, or valid same-endpoint pagination links without
`rel="next"`. Missing framing, malformed/duplicate links and unrelated
destinations provide no terminal proof. Links are never followed; subsequent
reads still construct the next numbered page through the same credential owner.
Headers and body share the unchanged capture bound. A terminal page can complete
within the original page budget; exhausting that budget without proof, or
reaching the original pull limit, remains partial.
There is no automatic retry or page-size fallback.

For an explicitly selected GitHub.com-only query alternative, see
[compact GitHub inventory](compact-github-inventory.md). Its separately
declared optional profile and response leave these REST defaults unchanged.

Passive `inventory --contract --json` additively advertises
`inventory_page_size` with version 1, option `--page-size`, minimum 1, maximum
50 and default 50. A consumer requiring smaller pages must discover that
capability from its executing native runtime before sending the new option;
missing support is unavailable for that selection, not permission to replay
with a larger page or silently raise a budget. Discovery rejects a selected
page size and acquires no credentials. Existing result and credential schemas,
ordinary callers and provider rollback without this optional selection remain
unchanged. This receiver-first extension does not switch any service consumer.

Typed GitHub/Gitea `snapshot` and `inventory` calls can explicitly select
`--http-profile direct-v1`. Omission retains `legacy`: existing `gh`, proxy,
curl configuration and ambient-account behavior are not silently changed.
The option requires `--credential-command`; native Python callers can use
`providers.observation_credentials.with_http_profile(source, "direct-v1")`.
Other providers refuse this profile before credential acquisition.

Typed Gitea `snapshot` and `inventory` can also select
`--expected-account <login>` with `--http-profile direct-v1`. The selected
provider first reads its authenticated `/user` through the same bounded GET
owner. A missing, malformed, duplicate or nonmatching login refuses the whole
operation without repository reads; login comparison is case-insensitive.
Legacy tokens, missing typed/direct selection and unsupported providers refuse
before credential acquisition. Omitting the option adds no actor request.

Each later request still acquires and admits current credentials. Within a
guarded operation, the token and complete forge binding must remain equal to
the material used for actor verification. Rotation, withdrawal or expiry
refuses before the next repository send, not a silent replacement or another
actor query. The earliest reported material-use deadline is retained; a later
expiry cannot extend it. Credential material is neither persisted nor included
in diagnostics or results. Actor equality does not grant repository access.

The actor read consumes one acquisition and native GET. Guarded inventory has
at most `max_pages + 1` GETs; its actor read is not an inventory page. Snapshot
verification stays **inside** the existing 64-acquisition maximum and any lower
`--max-credential-requests` limit, including a limit exhausted by verification.
Original deadlines and outer request reservations remain the caller's.
Passive `inventory --contract` advertises the optional
`observation_account_guard` version-1 object, including its option, Gitea and
direct-v1 support, one extra inventory request and in-budget snapshot behavior.
Discovery rejects account selection and acquires no credentials. Check the
selected executable's declaration before emitting the option; rolled-back or
absent support is unavailable, not permission to fall back unguarded. Result,
storage and credential-envelope schemas are unchanged.

The direct profile reuses the native provider's GET endpoints, parsing and
per-page credential renewal, but invokes curl with `-q` first (no default
configuration), HTTP/1.1, URL globbing off, proxies disabled, configured retries
zero, redirects disabled and HTTPS-only URLs. Authorization goes through stdin,
not process arguments or a token environment override. Captured responses remain
byte-bounded; authorization loss aborts the observation without fallback.
Caller-selected pages still make distinct requests. A redirect is an unsuccessful
read, never permission to follow it with the credential.

Passive `inventory --contract --json` adds `observation_http_profiles.direct-v1`
with its option, supported providers, enforced transport settings and
`requires_binary_qualification: true`. This receiver-first declaration is not
proof about the selected curl executable, TLS backend, trust store, environment,
credential issuer, or physical-send count. A consumer requiring bounded actual
provider traffic must qualify that executing generation and include external
issuance/verification requests in the original shared allowance. No old syntax
is deprecated; consumers must discover support before sending the new option.

For example, the prefix may invoke the separately installed
[Fleet credential command](../../../fleet-manager/docs/gateway-runtime.md)
with its explicit worker policy, source/account and exact `ForgeScope`.
Worktrees imports no Fleet package or provider issuer. Each acquisition runs
that command in the existing caller-owned process scope with a 15-second
deadline, 64 KiB stdout and 8 KiB stderr budgets; the enclosing snapshot
caller's shorter deadline still applies. Normal return confirms helper cleanup;
an unconfirmed cleanup preserves the canonical process-custody exception rather
than disguising it as a retryable credential failure.
The command must emit exactly one version-1
`fleet-manager.forge-credential` object with `token`, `expires_at` and the
complete `forge` binding. Unknown/duplicate fields, malformed output,
failure/timeout and expired or mismatched material refuse the read without
replaying captured stderr or falling back to ambient credentials. Tokens
travel only through captured stdout into the existing native transport, never
into snapshot state or process arguments. There is no command-result cache.
The unchanged native driver checks every acquired binding immediately before
the provider request, including pagination.

Policy selectors are conjunctive and case-insensitive: `name`, `policy_id`,
`context_name` and `context_genre`. Each rule needs a selector; conflicting
classifications are errors. Kinds are `agent`, `human` or `composite`, never
`ignore`. A composite failure may wait on evidenced prerequisite gates, but it
is not passed or waived. If its prerequisites clear and it remains failed,
it is actionable rather than indefinitely excused.
Unknown keys and malformed observation values are configuration errors.

## ADO review and discussion semantics

Current ADO votes persist across source pushes. Observation does not reset them
or require an approval's commit tag to match the head. Provider-reset required
reviews are reflected by the current native votes, not a client-side code-owner
heuristic.

The non-author minimum and approval after the latest source push are independent.
A native approval event from anyone, including the author, can satisfy the latter
without satisfying a separate non-author minimum. Freshness comes from structured
native vote-update events and iteration/push timestamps, not a current positive
vote, local observation time or parsed comment prose.
An approved native policy explicitly requiring approval on the latest/every
iteration can also establish freshness when its evaluation is bound to the
current iteration or started after the source push. A stale evaluation or a
minimum-reviewer policy without that requirement is not such proof.

Required reviewer/group votes are evaluated independently. One person may
contribute to multiple native group rollups; no disjoint assignment is imposed.
An association alone does not override a native required group's reset vote.

Discussions retain their native ID, comparison iteration, last comment identity
and resolution status. An author reply does not resolve an active thread, and
moving to another iteration does not silently resolve older feedback.
Unknown statuses remain unknown. A thread-wide revision fingerprint also
detects edits or deletions before the last reply, without persisting comment
bodies in observation state.

ADO vote changes do not use synthetic chronological review IDs. The existing
opaque wait cursor additively retains target-bound observation fingerprints and
the native vote-event watermark. New transitions include `review_changed`,
`threads_changed`, `policies_changed`, `gates_changed` and `ready_for_human`.
Fresh same-actor approval and resolution/policy changes remain observable even
when the aggregate verdict or CI rollup is unchanged. Selected `review_changed`
waits include native vote-history changes without duplicating that transition
when both current votes and history change. Existing legacy cursors
remain readable; a foreign or corrupt observation cursor is refused.
Rejection inference from current votes requires a new actor/vote pair, not an
unchanged blocker alongside another reviewer's approval. The optional cursor
cache retains at most 16 negative actor/vote digests and is omitted when it
cannot fit the cursor limit. Incomplete observations retain unknown actor/vote
state instead of treating an unavailable reviewer read as an empty vote set.
The driver reports `votes_known` separately from overall read completeness;
intentionally disabled reviews also leave the cursor's actor/vote state unknown.
Enabling reviews later cannot turn an unchanged existing vote into a new rejection.
Legacy or over-capacity evidence does not
synthesize rejection events; native negative events and general
`review_changed` notifications remain available.

## Evidence and transport limits

The native driver reads the documented Git 7.1 PR/iteration/thread/status APIs,
the policy 7.1-preview.1 evaluation API and current build metadata/timelines.
The Git target-branch policy-configuration roster uses repository/ref scope and
documented continuation tokens; policy evaluations use top/skip paging.
An empty evaluation list is not proof of no required policies. Missing required
unconditional branch-policy evaluations or configuration-revision mismatches
remain unknown. The branch roster also includes repository-only settings and
path-filtered policies; their mere presence does not prove they apply to this
PR. Native PR evaluations decide conditional applicability, including
`notApplicable`; no client-side path-glob approximation creates requirements.
An applicable conditional policy still requires current configuration evidence.
Evaluation and native-status recency use parsed, timezone-normalized timestamps,
not lexical date strings or arbitrary evaluation IDs. Missing timestamps or
conflicting records at the latest instant leave policy evidence unknown.
Unhandled continuation,
repeated pages, record/byte limits and malformed data produce explicit incomplete
evidence, never a complete empty result.

Source/merge-candidate movement during traversal triggers a fresh complete read.
Stale build/policy evidence cannot green the current source push. Configured
human/composite policies are not flattened into an independent build failure.
HTTP reads enforce the remaining absolute budget before each raw socket receive,
below HTTP buffering, header parsing and chunk framing. A slow stream cannot
renew the budget by sending fragments. Redirects are rejected; authentication
stays in memory rather than child-process arguments. No broad retry, pipeline queue,
approval, presence action or policy bypass is performed by observation.
