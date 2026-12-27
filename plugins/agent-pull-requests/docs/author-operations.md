# NAtive author operations

The native frontend delegates to the selected Worktrees runtime. It does not
keep another PR-policy, credential or source-custody store. Substitute the exact
attributable commands from the session command catalogs below; an executable
on `PATH` or a package version is not a capability response.

```text
<PR command> author-capabilities --repo project/repository --worktrees-command <Worktrees command> --json
<PR command> create --repo project/repository --head feature/fix --title "Fix" --body-file <description-file> --draft --source-workspace <absolute-source-root> --expected-head <full-commit> --worktrees-command <Worktrees command> --json
<PR command> update --repo project/repository --number 42 --body-file <description-file> --reviewer <identity-id> --work-item other-project/123 --worktrees-command <Worktrees command> --json
<PR command> ready --repo project/repository --number 42 --worktrees-command <Worktrees command> --json
<PR command> push --repo project/repository --workspace <absolute-source-root> --head feature/fix --expected-head <full-commit> --worktrees-command <Worktrees command> --json
<PR command> status --repo project/repository --number 42 --worktrees-command <Worktrees command> --json
<PR command> wait --repo project/repository --number 42 --timeout 600 --worktrees-command <Worktrees command> --json
```

The claimant remains the invoking managed worktree, or an explicit
`--claimant-dir <abs-path>` pointing at that tracked worktree when invoking
from an arbitrary working directory. The explicit registered
target selects provider, endpoint, credentials, configured base and publication
policy; it never inherits the caller's unrelated merge rights. New author
operations are advertised individually by `pr-author-capabilities` schema 1.
The frontend checks that actual response before the dependent operation.
Missing or older peers refuse: no raw forge fallback, automatic update,
credential workaround or silent switch to GitHub.

## One-shot status when a federated read times out

`master_timeout` means the managed read could not confirm the PR's state;
it does not mean the reviewer is stalled or the PR has no verdict. In
`status` and `wait` JSON, `retryable: true` on a single-PR query timeout
allows a later read within existing backoff and time limits. It does not
replay the timed-out request or extend a deadline. `refresh_hint_sent: true`
means the master acknowledged a hint before the recovery query failed; it
does not attest to fresh facts. A hint without an acknowledgment is not
safe to replay on the basis of these fields.

For a one-shot comparison or when the managed read remains unavailable, use
the explicit `status --repo ... --number ... --worktrees-command ... --json`
form above. It reads through the selected Worktrees owner without consulting
or updating the federated snapshot. Treat this as a separate observation, not
as a managed watch transition, and do not replace the watch with a direct
polling loop. Verify the full current head and the target's configured
review, checks, thread and consent gates before any later write. Older
clients may report `retryable: false` for this timeout; the explicit native
read is independent of that diagnostic.

## Arbitrary-CWD claimant custody (`--claimant-dir`)

Native `author-capabilities`, `create`, `update`, `push`, `ready`, `nudge`,
`resolve-thread`, `reopen-thread`, `comment`, `review`, `merge`, `complete`,
`cancel-creation`, and `associations` accept `--claimant-dir <abs-path>`.
`author-capabilities` advertises this frontend support via
`frontend.claimant-dir: true` (plus `frontend.comment-post: true` and
`frontend.review-submit: true` for candidate-fenced GitHub/Gitea feedback).

Before any capability probe or Worktrees dispatch, the frontend validates that
`--claimant-dir` is an absolute path to an existing directory without control
characters; invalid paths refuse locally while preserving each command's
versioned `not-attempted` failure envelope. When valid, the frontend anchors
any relative caller file/workspace paths (`--body-file`, `--source-workspace`,
`--workspace`, `--config`) against the caller's original working directory,
strips inherited `GIT_*` repository selector environment variables (`GIT_DIR`,
`GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`, `GIT_OBJECT_DIRECTORY`,
`GIT_ALTERNATE_OBJECT_DIRECTORIES`, `GIT_PREFIX`), and spawns the selected
Worktrees runtime inside `cwd=<claimant-dir>` so Worktrees resolves claimant
custody and project policy strictly from that directory. Passing a non-worktree
directory still refuses inside Worktrees with no CWD fallback.

## GitHub and Gitea title and description updates

For an enabled GitHub or Gitea target, `operations.metadata-update: true` admits the
existing native `update` / Worktrees `pr-update` path for title and description
changes. Supply at least one of `--title`, `--body` or `--body-file`; body and
body-file are mutually exclusive. Files are read as UTF-8 by the owner without
newline translation. GitHub/Gitea reviewer, work-item and publication-origin/label
options refuse on this path. Azure DevOps retains its existing broader metadata
support.

A description update preserves the selected PR's published source marker,
including its original root/encrypted fields, rather than taking the updating
caller's identity or current attribution configuration. Literal Markdown
examples remain authored content. A conflicting, ambiguous, malformed or missing
original marker refuses before description mutation. This includes anonymous
PRs: ordinary edits do not infer opt-out or recover a missing marker from local
tracking. Title-only edits leave the description untouched. For eligible private
repositories, use the separate source-owner recovery operation below.

The selected provider reads the exact target before writing, updates requested
fields only, then verifies authoritative readback. Terminal or malformed targets
refuse. GitHub drafts remain drafts. Gitea title edits retain the existing
recognized draft/WIP prefix and cannot introduce one on an unprefixed title.
The owner uses built-in and target-configured `wip_title_prefixes`, requires
boolean native draft evidence for title edits and verifies it after writing.
Both titles must also retain the same result under the shared configured-WIP
classifier, independently of native draft state.
Unknown native prefixes or contradictory draft/title evidence refuse title
editing; body-only edits remain available. No prefix is inserted or removed
automatically. Configure nonstandard prefix policy on the actual target rather
than assuming another instance's defaults.

The version-1
`agent-worktrees.pr-metadata` result retains repository/PR identity and
`actions.title` / `actions.description` with `not_attempted`, `confirmed`,
`failed` or `unknown`. Only complete confirmation has `ok: true` and exit 0.
Confirmed actions report whether the field changed. Partial failure leaves later
actions unattempted; lost responses are reconciled by reading, not automatic
replay. A lost or invalid native owner response retains the selected PR as
unknown at the frontend too.

No create, push, comment, reviewer request, readiness, hold/consent change, merge
or claim settlement is performed. Readback is not atomic compare-and-swap and
cannot prevent another participant from editing later. Existing callers remain
usable; old or rolled-back selected runtimes refuse these optional provider features
before dispatch. Source support is not installed or live-provider qualification.

Gitea metadata currently uses its registered target's local credential
configuration. Gitea does not advertise `worker-policy-config`: credential-free
exported worker policy cannot supply that authentication, and the owner does
not borrow an ambient or unrelated target's credential. Native calls with
delivered `--config` therefore refuse this optional Gitea composition before
update dispatch. Existing GitHub/Azure DevOps worker-policy support is unchanged.
Gitea body JSON travels through the existing HTTP owner's stdin path, not a
large process argument.

### Recover missing plaintext opening attribution

Run from the original managed checkout with its exact Worktrees ID and the
normal non-admin Gitea author identity. Select the exact branch-required
status and its Gitea workflow. The trusted workflow must run on PR edits, and
one step must run `if ! python3 -I …; then` (or use `"$PYTHON"` initialized
to `python3`) and immediately post the protected status as failed and exit
nonzero on checker failure. The same writer posts success directly after
the gate; workflows whose status depends on another checker are unsupported.
The step must fetch the base and head and verify
its detached checkout of the exact PR head before running the checker, with
no working-directory override or path filters on the edit trigger.
The job and step must be unconditional and blocking; the status POST binds
`GIT_HOST` to the configured endpoint, `REPO` to `github.repository`, and
`HEAD_SHA` to `github.event.pull_request.head.sha`.
Recovery runs that checker with the native Gitea edit-event fields. Both
workflow and checker must match the configured protected base and PR head;
recovery never executes a changed script from the PR. Even a trusted checker
runs in a local Linux Docker container without network, host mounts, elevated
capabilities or host credentials. Supply the immutable image ID of an
approved, already-installed, volume-free Python and Git image; recovery does not
pull an image or fall back to host execution. The current PR head must be
available in the source Git object store with its base for a bounded,
local pack. Recovery requires Git 2.45 or newer and a non-shallow clone;
neither Git nor Worktrees can be launched from the source checkout.
Recovery runs the checker from an isolated detached checkout
at its repository path with both revisions available, the PR event, and
supported non-secret Actions inputs. It refuses custom checker inputs; the
status publisher's credentials and run URL are not passed to the checker.
Recovery reserves an `attribution-checker-inflight` receipt under the PR
client's private state root before launching checker Git or Docker processes. It releases that
receipt only after checker and container cleanup. A retained receipt blocks
later invocations, including after a CLI restart; do not clear it or remove
its private scratch while its process or identified container is unsettled.
Reservation and operation-phase updates are atomically flushed to storage;
if the client cannot confirm durability, it does not launch the next operation.
Native handles do not transfer across CLI exit. Caller-death containment
does not prove that Docker has settled the request.
A name `not found` after unconfirmed container creation does not release
this receipt, even after the client reboots: the Docker engine may still
finish creating it. If native process creation definitively failed before
Docker could run, recovery releases the fence without an engine lookup.
`attribution reclaim-checker --owner <owner>` can retire a matching unstarted
or settled receipt on the same boot after acquiring the exclusive owner lock.
The settled receipt remains until scratch cleanup completes; the command
then removes the blocking fence atomically. After a reboot of the same
host, it can also retire a receipt for work that started.
If Docker was invoked, this command verifies
the exact container name or ID and owner label on the local Docker endpoint
before removal. An unreadable receipt or a same-boot native cleanup remains
fenced; this command does not kill a host process or guess ownership.
Recovery requires an enabled workflow with one job and one supported Bash
checker/publisher step. Job containers, environments, strategies,
dependencies and additional steps are not modeled and are refused.
Recovery also requires
an open same-repository PR, explicit plaintext policy, affirmative private
visibility, and one active PR claim on the selected worktree.

```text
<PR command> attribution recover --repo project/repository --number 42 --worktree <exact-id> --checker-workflow .gitea/workflows/metadata.yml --required-check checks/metadata --checker tools/check-pr-attribution.py --checker-image sha256:<local-image-id> --worktrees-command <Worktrees command> --dry-run
<PR command> attribution recover --repo project/repository --number 42 --worktree <exact-id> --checker-workflow .gitea/workflows/metadata.yml --required-check checks/metadata --checker tools/check-pr-attribution.py --checker-image sha256:<local-image-id> --worktrees-command <Worktrees command> --confirm --expected-revision <preview-revision> --confirmation <preview-confirmation> --preview-at <preview-at>
```

Recovery requires the Worktrees native opening receipt to prove that the
exact PR selected plaintext when opened. For older Worktrees records, the
pre-publication reservation must also match the original successful
`create-pr --json` result, including its full head, exact PR number and
URL. Supply the original result using `--creation-receipt <absolute-path>`
alongside the native opened event. That route requires a native source
whose recorded machine matches its execution identity. A branch-only
reservation, backfilled flag or repository default is never sufficient.
Opt-out and codename modes are never upgraded to plaintext. The opening head and original marker absence
come from an acknowledged Worktrees creation record or a trusted, previously
retained native `pull_request` **opened** event passed with `--opening-event
<absolute-path>` on both calls. The event must match the native repository, PR URL, creation
time, author and source branch. An original `create-pr --json` result passed as
`--creation-receipt <absolute-path>` can corroborate the opening head but
cannot prove marker absence by itself. A reuse, dry run or later push is not an
opening receipt. Supply only authentic retained records, not reconstructed
files or the current PR head. Missing or conflicting evidence refuses recovery.
If the native creation response already showed a source marker, recovery
refuses even if a later description or retained event claims otherwise.
For a native APR open, supply `--creation-ledger <absolute-path>
--creation-key <key>` to read the matching completed create receipt without
changing its ledger. This is preferred original-head evidence and must match
the exact provider PR and claimant; it does not establish plaintext policy.
A PR opened directly by `agent-pull-requests` without frozen Worktrees
attribution policy is not recoverable, even if its ledger and opened event
are valid.
A matching ledger receipt also does not establish marker absence. Supply
an acknowledged Worktrees creation record that proves absence or the
original provider opened event. Native revision zero does not prove
absence: migrated PRs can have prior edits even at revision zero.
Current tips and reflogs are not opening evidence.

Dry run verifies the exact proposed description with the selected checker and
returns a JSON receipt with `expected_revision` and `confirmation`, not the
plaintext append. Confirmation binds the target, original body revision,
evidence, checker, checker-visible event and proposed description. Pass `at`
from the receipt as `--preview-at` to retain the checked audit line.
Confirm repeats these checks and uses Gitea's native `content_version`
precondition to append the marker and audit line without rewriting any
existing text or other PR field. Before applying, recovery rereads and
compares the checker-visible event; the native precondition fences only the
description revision, not later label or other metadata changes. The line
records the authenticated author, UTC time and evidence fingerprint in the
description's native history; the `agent-pull-requests.attribution-recovery.v1`
receipt also identifies the validated opening head and checker digest.
Conflicts leave the concurrent edit intact. An unconfirmed write is never
replayed automatically; inspect the PR before retrying.

The preflight does not prove that Gitea will schedule the edit, or that its
job token has effective code-write permission. `--require-scheduling-proof`
refuses before any write when native policy is not available to the author;
an explicitly read-only workflow is refused even without this option.
After a confirmed write, the command reports `applied: true` and a separate
`required_status: pending` receipt before attempting cache invalidation
or observing the native provider. Cache invalidation is best effort; if it
is interrupted, the final result still reports the edit and unverified CI.
Candidate diagnostics require the exact context and commit, a matching
Gitea Actions run for this PR, the edit's correlation value, and the
digest of the provider's original body. The original body must come from
the native `changes.body.from` field, not from the current body containing
a marker. Gitea's stock Actions edit notifications on the qualified
releases do not supply that field, so they cannot produce a matching
diagnostic this way. Where the field is available, the status target must
be the canonical native run URL:
`${{ github.server_url }}${{ github.repository }}/actions/runs/${{ github.run_id }}`
(Gitea includes the trailing slash in `server_url`).

A pre-existing green status, an unrelated run, or a status without the
correlation never confirms recovery. Neither does a matching custom status:
Gitea accepts its text and URL from the publisher, and its author API does
not authenticate the link to the publishing job. The qualified versions
therefore support revision-fenced writes but not authoritative CI
confirmation for this check. Every confirmed edit is reported separately
from diagnostic-only CI observations. `--status-timeout` bounds observation
(default 30 seconds, maximum 120); observation stops sooner after the first
fully rechecked candidate. Either way, the result is `applied: true`,
`required_status.state: unverified`, and exit 3. The diagnostic distinguishes
a matching but unauthenticated candidate from missing evidence. Neither
result repeats the description write.

Confirmed recovery supports Gitea's 1.26, 1.27 and 28 release series. The
exact PR must expose the native content revision; unknown versions refuse.
GitHub and other providers without a supported description compare-and-swap
refuse before writing. The Worktrees recovery-marker request is additive to
the existing version-1 `attribution-prepare` response. A peer that rejects
the new request or cannot prove the exact plaintext marker is not a fallback
publisher. Recovery leaves ordinary foreign-branch creation and its
publication checks unchanged.

## Explicit worker policy

After separately authorizing author work, use the existing
[worker policy export](../../agent-worktrees/docs/pr-publication-checks.md#delivering-policy-to-a-worker)
with `--include-author`. Ordinary exports remain read/check-only.
The selected Worktrees runtime advertises `operations.worker-policy-export`
and `operations.worker-policy-config`; this frontend separately advertises
`frontend.worker-policy-config` in its `author-capabilities` response.
These additive schema-1 capabilities are independent of package versions.
Do not infer frontend support from the Worktrees peer's declaration alone.

On capable peers, `author-capabilities`, `create`, `update`, `ready`, `nudge`,
`resolve-thread`, `reopen-thread` and `push` accept
`--config <delivered-worker-policy>`. The frontend checks the actual peer
response before the dependent author operation, and forwards the same explicit
file. Missing files, unsupported old peers and mismatched worker targets refuse
without effects or an ambient-policy fallback. Old callers without this option
retain their existing behavior; provider rollback requires that old supported
route or a truthful unsupported-contract result, never replay after an uncertain
write.
An explicit file containing the reserved `pr-worker` binding must identify it
with `repo_name: pr-worker`. Missing or different markers refuse during
capability reporting and author operations rather than loading ambient policy.

The reserved exported `pr-worker` binding is target-scoped in memory. Author
operations use its declared PR policy without inheriting a same-slug registry
entry or checkout policy. Caller custody and metadata locking still use the
invoking project's configuration, separately from that target policy. The
worker binding does not become the claimant worktree: source and PR claims
still belong to the invoking managed caller. Publication-origin selection uses
the delivered target declaration independently of the caller's origin policy,
and does not activate itself merely because the file contains a declaration.
Exported policy carries
no credentials, self-approval, self-merge role or bypass grant, and does not
authorize dispatch, publication, auto-completion or a human-only action.
Status/wait and subscription routing remain unchanged by this author-only
configuration option.
Author exports preserve the target's configured automated `reviewer` binding;
they do not grant a worker arbitrary reviewer selection.

PATs are not required. The legacy ADO path reuses its existing Azure CLI/Entra
authentication when no compatibility credential is selected. That is not proof
that a remote worker can use a host credential relay; guest Azure CLI login is
not a substitute for an approved relay adapter.

### Typed source-push observation

The native `push` command additionally accepts
`--credential-command <trusted-non-secret-JSON-argv>`. Before use, discover
`frontend.source-push-observe-credentials: true` and
`operations.source-push-observe-credentials: true` from `author-capabilities`
against the selected frontend and Worktrees runtime. These are additive
schema-1 declarations, independent of package versions.

The frontend checks the receiver capability before forwarding the option.
Missing support, an unsupported provider or rollback refuses before dispatch,
without credential acquisition, effectful syntax probing or another publisher.
Old callers that omit this selection retain their existing route.
The response must include the exact `provider_observed_head` as well as native
Git readback before the frontend can confirm success.

The [Worktrees contract](../../agent-worktrees/docs/pr-publication-checks.md#typed-ado-observation-alongside-source-push)
keeps immutable worker policy, claimant custody and native Git credentials
separate from observe-only ADO credentials. No raw token, token environment
override, local Azure CLI fallback or new secret store is used on the selected
typed read path. The argv names the existing authorized owner; it never
contains a token. Other author operations do not inherit this credential, and
activated publication-origin labels cannot be combined with it.
Lost or failed provider readback after transport retains the original
`pushed`/`unknown` outcome; observe and reconcile, never automatically push again.

## Local source reconciliation is not finalization

```text
<PR command> complete --repo owner/repository --expected-branch <local-branch> --expected-head <full-commit> --worktrees-command <Worktrees command> --json
```

Run this optional native operation from the exact Git top level of the managed
source worktree to reconcile. The selected receiver must advertise
`operations.local-source-complete: true` in its version-1 author capabilities.
The current source owner's configuration must resolve the explicit target to
that same repository. No arbitrary workspace, positional worktree, PR number
or delivered `--config` is accepted. The owner checks the existing record,
repository, clean source and exact branch/full lowercase commit ID under the
existing publication/metadata locks. A worktree-local completion lock excludes
overlapping completions; publication and metadata admission locks are released
before fetches and Git hooks, then reacquired in that order for source rechecks.
Provider-aware repository comparison accepts equivalent Azure HTTPS/SSH URLs
without accepting another repository. Request-scoped Git isolation prevents
inherited repository/index selectors from redirecting nested Git helpers
without changing the caller's environment.

The adapter invokes Worktrees' existing `pr-complete` algorithm. It preserves
post-merge work, proof-checked squash boundaries and original-tip recovery refs;
it does not push, mark a PR merged, settle claims or finalize a worktree/effort.
Legacy `pr-complete [worktree]` retains its existing result and behavior when
none of the new guarded fields is supplied.

`--dry-run` returns a `preview`: fetching may update remote-tracking refs, but
the source branch/index/files are not reconciled and no completion backup is
created. A successful non-preview result is `confirmed`. Neither is evidence
of a forge merge: the existing owner can also preserve unmerged work through
rebase. `not-attempted` means admission refused before reconciliation;
`unknown` means completion/source state is unconfirmed. Errors after invoking
the Git owner retain its complete original result and any recovery ref.

The version-1 `agent-worktrees.pr-source-complete` envelope preserves the
selected repo, admitted source, expected branch/head, mode and original owner
result. JSON mode preserves valid owner evidence even on failure; nonzero exit
never becomes client success. Lost, malformed, mismatched or oversized results
remain unconfirmed. Inspect the same source and retained recovery refs before
another intentional attempt; there is no replay, raw Git/forge fallback or
automatic runtime update. Unsupported/rolled-back receivers refuse before
the new effectful syntax. Source support is not installed/platform acceptance.

## Draft readiness is not merge consent

Native `ready` requires the selected Worktrees runtime's optional
`operations.draft-ready: true` capability. The explicit-target owner supports
enabled Azure DevOps and GitHub bindings (Gitea draft state is title-prefix
coupled and stays unsupported here). It invokes Worktrees' `pr-author-ready`,
not tracked `pr-ready`; the latter retains its original tracked selection and
legacy hold-release behavior.

The explicit author operation reads the selected PR's actual repository,
number, active lifecycle and boolean native draft state before a single
draft-only update, then verifies authoritative same-target readback. An
already-ready PR refuses without a write. No hold label, consent,
auto-completion, vote, reviewer, title, source or claim is changed.

Its `agent-worktrees.pr-ready` version-1 result retains `repo`, `number`,
`provider` and `actions.draft.status`. Only `confirmed` has `ok: true` and
exit 0; `not-attempted`, `failed` and `unknown` exit nonzero. Synthesized failures retain that same schema/version and the provider
when already resolved; pre-dispatch refusal may have `provider: null`.
A lost native response preserves the selected target as unconfirmed rather than falling
back or replaying. Reconcile this same PR through observation before another
intentional attempt. Provider readback is not atomic compare-and-swap and
cannot prevent a later participant change. Unsupported or rolled-back peers
refuse only this optional operation; existing supported commands remain usable.

## Reviewer requests are not verdicts

```text
<PR command> nudge --repo owner/repository --number 42 --worktrees-command <Worktrees command> --json
```

Native `nudge` requires `operations.reviewer-request: true` from the actual
selected Worktrees runtime. The initial explicit-target owner supports enabled
GitHub bindings and invokes `pr-author-nudge`, not tracked `pr-nudge`.
The latter retains its original tracked selection and normal unsupported/no-op
behavior. Unsupported explicit targets refuse only this optional feature.

The target's configured automated reviewer is the only selection. An
unbound/unmapped reviewer is a normal no-op without credential acquisition.
For a mapped reviewer the provider checks authoritative target identity,
active lifecycle and non-draft state, then sends one `requested_reviewers`
request through its existing transport. No comment, coding-agent mention,
hold, consent, vote, source, merge or claim mutation is performed.

The `agent-worktrees.pr-review-request` version-1 result retains `repo`,
`number`, `provider`, `supported`, `requested` and
`actions.review_request.status`. Only `accepted` and `no-op` have `ok: true`
and exit 0. Only `accepted` has `requested: true`; it means API acceptance,
not a new review, a pinned review head or merge permission. `not-attempted`,
`failed` and `unknown` exit nonzero. A generic subprocess error or lost or
malformed response after dispatch stays unknown, not a known rejection.
The frontend validates the versioned identity and outcomes and never replays
or falls back. Observe the same PR before deciding on another intentional
request; no fresh verdict does not prove that the earlier request failed.

## Selected native thread resolution

```text
<PR command> resolve-thread --repo project/repository --number 42 --thread 9 --expected-candidate sha256:<64-hex-digits> --expected-thread sha256:<64-hex-digits> --operation-id fix:thread-9 --worktrees-command <Worktrees command> --json
```

Requires the selected runtime's optional `operations.thread-resolve: true`,
enabled Azure DevOps or GitHub bindings, and the invoking claimant worktree.
Worktrees' owner is `pr-thread-resolve` with the same target, native thread,
expectations and operation ID. Neither command accepts bulk selection,
tracked selectors or provider/account overrides. Azure DevOps requires a
positive numeric native thread ID; GitHub requires an opaque GraphQL thread
node ID (`PRRT_...`) and refuses bare numeric display indexes. Gitea remains
unsupported; legacy bulk resolvers are never an effectful fallback.

Obtain expectations from a fresh native `threads` report. Its additive
`resolution_candidate` has `available`, `changed`, `candidate` and `error`.
Only `available: true` supplies `candidate.fingerprint`. On ADO, version 1
hashes the canonical endpoint, target project/repository/PR, source
project/repository, both refs, head/base/common commits and current source
iteration; on GitHub, version 1 hashes the normalized endpoint, target
repository/PR node IDs and slug/number, source repository/owner, both refs and
head/base commits.
An unavailable result may retain `observed_candidate` separately.
Missing native count/nested-comment evidence, ambiguous IDs or candidate movement
cannot supply an expectation, even when the baseline report is complete or exits 0.
Use the selected native thread's existing `fingerprint` for `--expected-thread`;
a display index is not a native identity.

The owner requires actual authenticated principal and effective native
permissions (ADO read/PR contribution at repository and target branch; GitHub
thread `viewerCanResolve`/`viewerCanUnresolve`, falling back to repository
`ADMIN`/`MAINTAIN`/`WRITE`/`TRIAGE` permission or PR authorship only when those
fields are absent, on an `OPEN` PR). It brackets complete candidate/thread reads and rechecks before
dispatch. Only a live active/unresolved discussion qualifies (on ADO, with
native iteration association); resolved, closed, pending, deleted and
system/vote-only threads refuse. Comment ownership is not a substitute for native
action authority. Capability reporting grants no operator authorization.

The sole intended effect is `{"status":"closed"}` on ADO or
`resolveReviewThread` on GitHub for that exact thread, through the existing
consumed-before-write ledger. No reply, marker comment, sibling resolution,
vote, consent, hold, merge, source or claim is changed.
`agent-worktrees.pr-thread-resolve`, version 1, retains exact requested identity,
operation ID, provider/principal, expected/observed evidence, `reason`, `error`
and `actions.resolution.status`. Only `confirmed` has `ok: true` and exit 0.
`not-attempted`, authoritative `failed` and `unknown` exit nonzero.

This is **preflight plus readback, not atomic compare-and-swap**. Confirmation
requires the authoritative same-thread response, unchanged candidate and
resolved/closed readback with no content/identity change except resolution
status (and native thread-update timestamp on ADO). Comment authors, bodies and
timestamps may not change.
Lost, malformed, timed-out, late or changed readback stays unknown, even if a later
read sees a closed or resolved thread. Keep the same operation ID: consumed keys
reconcile read-only, and conflicting actor/candidate/thread bindings refuse.
There is no automatic second mutation, synthetic attribution comment or
alternate transport. Valid owner envelopes, additive fields and nonzero exits
are preserved; lost frontend output is unknown, not a retry instruction.
Isolated source controls do not qualify native Windows, installed/account/HTTP
or three-provider lifecycle acceptance.

## Selected native thread reopening

```text
<PR command> reopen-thread --repo project/repository --number 42 --thread 9 --expected-candidate sha256:<64-hex-digits> --expected-thread sha256:<64-hex-digits> --operation-id reopen:thread-9 --worktrees-command <Worktrees command> --json
```

Requires the selected runtime's optional `operations.thread-reopen: true`,
enabled Azure DevOps or GitHub bindings. Worktrees' `pr-thread-reopen` takes the
same selection and expectations. Reuse the fresh report, full candidate,
native principal/permission and provider-specific thread-ID requirements
described for [resolution](#selected-native-thread-resolution); neither
capability nor native permission supplies operator effect authority.

Only a live resolved discussion qualifies (ADO native `fixed`, `wontFix`,
`closed` or `byDesign`; GitHub `isResolved: true` on an `OPEN` PR). Active,
unresolved, pending, unknown, deleted, system/vote-only, incomplete or stale
evidence refuses. The sole intended effect is `{"status":"active"}` on ADO or
`unresolveReviewThread` on GitHub for that exact thread (GitHub readback status
is `active`, or `outdated` when the thread remains outdated); it does not
reopen the PR, reply, edit comments, vote, release holds, grant consent, merge
or change siblings. Legacy resolution commands and status choices keep their
meanings.

`agent-worktrees.pr-thread-reopen`, version 1, retains the same selected
identity/evidence fields, with `actions.reopening.status`. Only `confirmed`
has `ok: true` and exit 0. Preflight plus authoritative response/readback
requires the original candidate and unchanged thread content except status
and native thread-update timestamp; it is not atomic CAS or exclusive causal proof.

Use a new intentional operation ID. The existing action-scoped ledger consumes
reopening before dispatch, independently of prior resolution operations; this
is not global cross-command or cross-installation idempotency. Conflicting keys
refuse, and interrupted/unknown keys reconcile read-only without another PATCH.
Later observing an active thread cannot upgrade an original unknown outcome.
A stored confirmed result describes the original operation, not a promise the
thread remained active; independent reconciliation observations can show reclosure.
The conditional client preserves additive fields and uncertainty, with no raw,
bulk or effectful compatibility fallback. Source controls do not establish
native Windows, installed/account/HTTP or full lifecycle qualification.

## Candidate checks and source custody

Creation from an already-pushed branch with configured checks requires the
explicit reachable delegated source root and full expected commit. Worktrees
verifies its exact Git root, branch, canonical push destination, current base,
existing self-review/scope evidence and authoritative forge refs. Source or
target movement during preflight refuses before creating anything.

An admitted source workspace is not an unrelated managed caller checkout.
Publication retains the user's branch, Git hooks and ordinary fast-forward
protections. It does not rename the branch, rewrite published history or copy
commits from the caller. A refusal caused by remote work requires source-owner
reconciliation under the target's merge-forward/rebase policy, not a force push.
Read the source operation's returned disposition before retrying.

The initial adapter is `reachable-workspace`. An exported worker configuration
is policy, not source adoption or credentials. Remote-only receipt transport is
not advertised: self-supplied hashes cannot qualify an unseen source. Keep a
consumer's existing supported route until its actual installed replacement has
passed that consumer's acceptance.

ADO cannot atomically fence PR creation to both observed refs. Post-create
verification therefore reports `verified-after-create`, `changed-after-create`
or `unknown-after-create` without discarding the created PR identity or caller
claim. A successful response is not a promise that a branch can never move.

## Metadata repair and uncertain effects

`update` addresses an existing PR. Optional title/body values are exact
replacements; omitting either leaves it untouched. A body file is UTF-8 and
preserves multiline, blank-line, quote and Unicode content through provider
readback. Native create/update forward a body-file path to the owner rather
than expanding its contents into another process's command line; use files for
long descriptions and Windows argument-limit safety. Reviewer requests and
work-item links are additive, not replacement
of unrelated metadata. Work items are explicitly project-qualified. The
provider retains revision guards and verifies both relation endpoints.
Publication-origin labels compose with the existing additive label operation.

Inspect the returned PR identity and every action outcome, including on a
nonzero exit. Confirmed creation is not undone by a failed description,
relation, label or claim step. Reconcile unknown effects against that same
PR before retrying; metadata-only repair never repeats create or push.
Neither author checks nor reviewer requests cast votes, attest human presence,
approve a PR or authorize completion.

Observation is unchanged: native snapshots retain votes, approvals, policies,
threads and human gates independently. Bounded wait timeout is not terminal
completion. Durable shared subscriptions, thread-fenced replies and existing
evaluation requeue remain their existing owners' operations, not a second
author-side watcher or per-task polling service.
