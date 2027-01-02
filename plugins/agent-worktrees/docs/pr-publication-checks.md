# Built-in publication checks

`pr.publication_checks` opts a repository into local self-review receipts and
scope checks. Omission preserves existing publication behavior. These are fixed
built-ins, not an executable/plugin registry; they never write native reviews,
votes, thread status, approvals or provider policy.

```yaml
pr:
  publication_checks:
    features: { self_review: true, scope_report: true }
    review_lenses_path: .checks/review-skills
    allowed_paths: null
    guidance: Review purpose as well as correctness before publishing.
```

The same strict block is supported in related-repository PR declarations.
Unknown keys, non-boolean features, unsafe paths and executable configuration
are refused. `review_lenses_path` is optional and has no organization-specific
default. When set, it must contain immediate `<lens>/SKILL.md` files; their
content participates in the effective-policy fingerprint. Without a configured
corpus, name the review guidance actually used. `allowed_paths: null` (or absent)
is report-only; `[]` allows no changed files. Globs match path segments: `*`
does not cross `/`, `**` spans zero or more segments, and `folder/` includes
descendants. A task allow-list only narrows the repository allow-list.

Use the attributed central command, never a free-floating repository script:

```text
agent-worktrees pr-watch checks example/project lenses --workspace <worktree> --json
agent-worktrees pr-watch checks example/project record-self-review --workspace <worktree> --lenses runtime,tests --summary "Reviewed changed paths" --fixed "Added missing case" --json
agent-worktrees pr-watch checks example/project verify-self-review --workspace <worktree> --json
agent-worktrees pr-watch checks example/project scope-report --workspace <worktree> --since <previous-head> --allowed-path "src/**" --json
```

`--base` defaults to the resolved repository's remote/default branch. Receipts
bind the exact worktree/Git directory, base ref, effective configuration/lens
content and branch diff. Use the publication target's base spelling when
recording: a receipt for a different base does not satisfy publication.
`--expected-head` fences record/verification against a caller's observed HEAD.
Records are versioned JSON under that worktree's Git directory, never source
files. The recorded head and merge base are checked against the stored diff;
an unrelated base merge may preserve review only when the exact diff is
unchanged. Whitespace changes invalidate it. Malformed records, dirty tracked
files, missing/ambiguous merge bases and changed policy fail closed.
Diff fingerprints retain Git output as bytes and remove only `index ` lines;
invalid UTF-8 source bytes cannot collapse through replacement decoding.
Lens contents are likewise hashed as bytes. Receipts from an older decoding
implementation require a fresh review rather than an automatic upgrade.

The scope report includes merge base, each file's +/- counts, new-file status
and first branch commit/subject. `--since` reports joined/left/changed files,
including binary changes, without confusing unrelated base changes with branch
scope. JSON includes a `PROGRESS scope=...` line for milestone consumers.
An allow-list checks paths, not whether a change is a good idea.

## Source-push failure diagnostics

The selected runtime's schema-1 `pr-author-capabilities` response advertises
`operations.source-push-diagnostics: true` when source-push failures retain
both streams. This is diagnostic support, not permission to push or retry.
Older runtimes without the declaration retain their existing publication
behavior; do not run a push just to discover diagnostic support.

A failed `pr-push --workspace ...` transport returns an additive `diagnostics`
object with `schema: agent-worktrees.source-push-diagnostics`, `version: 1`,
`stage: push`, `returncode`, `timed_out`, independent `stdout` / `stderr` strings and
`stdout_truncated` / `stderr_truncated` booleans. The stage names the owning
push operation, not a proven failing hook or validation task. `returncode`
is Git's actual exit status when available, otherwise `null` (for example
when transport admission failed or the process timed out).
Timeouts preserve separately captured partial streams and prepend a timeout
notice to `error`, not to either captured stream. They do not retry the transport.

Streams are independently redacted before truncation to at most 4,096
characters each; oversized streams keep their beginning and end. URLs,
recognized credential assignments/headers, private-key blocks and known
GitHub-token, JWT and cloud-access-key shapes are masked. Length alone does
not classify paths, Git refs, commit SHAs or identifiers as secrets.
Detection removes ANSI/C1 terminal sequences and
recognizes Git's `remote: ` wrapper on folded headers. An unfinished or
structured secret value, including an unclosed quoted value or shell-traced
assignment or a YAML block scalar, conservatively masks the rest of that stream.
These are diagnostic excerpts, not raw-log exports
or a guarantee that arbitrary application output is safe to publish.
Review excerpts before sharing them outside their authorized audience.
The existing `error` string includes both sanitized excerpts for older readers.
Readers may ignore the additive object; diagnostic-aware readers must tolerate
its absence after rollback or when a failure occurred outside the push stage.

No retry, hook, lease, readback or publication-outcome semantics change:
an unsuccessful transport still reports `publication_state: unknown`.
Neither an advisory nor a captured error proves which stage failed, whether
the server changed, or that repeating the mutation is safe. Reconcile the
same source and invocation before any separately authorized retry.

## Delivering policy to a worker

`--workspace` selects the Git checkout, not the configuration source. Installing
the central command or supplying policy prose does not give a fresh worker the
host's resolved related-repository configuration. Export that effective policy
before dispatch:

```text
agent-worktrees pr-watch checks example/project export-config --workspace <absolute-worker-worktree> --base origin/main --output <private-dispatch-directory>/pr-worker.json --json
```

The workspace is a target-platform absolute path; export does not look it up on
the host. `--base` must use the selected repository's configured remote. It may
be omitted only when that binding already supplies a default branch. The new
output file contains the selected provider/endpoint, publication checks,
observation requirements, hold labels, WIP title prefixes and guidance, bound
to that worker workspace/base.
The resolved GitHub authority is pinned even when the host selected it through
`GH_HOST`, so a different worker environment cannot redirect the policy.
It does not copy host checkout/runtime configuration, machine identity, token commands, credentials or
publication/merge grants. Missing publication policy, an ambiguous workspace,
an endpoint containing credential/query data, or an existing output file
refuses export.

Existing exports remain read/check-only. To include separately authorized author
policy, first confirm `operations.worker-policy-export: true` from the selected
runtime's `pr-author-capabilities --repo <target> --json`, then add
`--include-author` to `export-config`. This preserves PR enablement, required-PR
and auto-complete-consent policy, approval requirements and completion options.
Required description sections, labels, attribution choices and push deadlines
are preserved too. An implicit codename default does not become explicit
attribution consent.
For explicitly scoped author commands, origin activation reads that target's
declaration, not the claimant's same-named or absent origin. Activation remains
explicit and command-scoped; merge-consent and hold labels remain forbidden.
It explicitly excludes self-approval, self-merge roles and policy bypass.
An explicit disabled policy remains disabled. No publication or merge is
authorized merely by possessing the file.

The native PR frontend's `author-capabilities` response separately advertises
`frontend.worker-policy-config: true`. Both that declaration and the selected
Worktrees peer's `operations.worker-policy-config: true` are required before
migrating author calls to `--config <delivered-file>`. Older peers keep their
existing invocation forms; missing support refuses the dependent author action
without raw forge fallback, automatic update or effectful retry. See
[native author operations](../../agent-pull-requests/docs/author-operations.md).

Deliver the file using the selected venue's supported input-file transport,
outside the product checkout. Retain the returned SHA-256 in the task input
inventory and require the worker to verify the delivered bytes before use.
Do not transcribe the policy, commit the artifact into the product repository,
or silently substitute defaults. Regenerate it when the selected host policy
or target workspace/base changes. Authentication remains the worker's own configured responsibility.

### Typed ADO observation alongside source push

The additive schema-1 author capability
`operations.source-push-observe-credentials: true` admits
`pr-push --credential-command <non-secret-JSON-argv>` for an enabled ADO target.
Discover it from the exact executing Worktrees runtime before sending the new
option. An older or rolled-back runtime without this capability is unsupported
for this selection; do not probe it with a push and retry another form.
Calls without the option retain their existing behavior.

This reuses the typed credential-command contract documented in
[PR observation](pr-observation.md). Each acquisition returns
`fleet-manager.forge-credential` version 1 with a live expiry, exact
provider/endpoint/repository binding, `permission: observe` and explicit
`authentication: bearer` or `basic`. A raw token is not this contract.
Acquisition failure never falls through to ambient credentials.

Keep the exported policy byte-for-byte unchanged and supply the trusted,
absolute credential-command argv separately. The selected owner must already
be authorized; the option does not issue, downscope or grant credentials.
The [Codespaces relay adapter](../../agent-codespaces/README.md#typed-ado-observation-credentials)
can provide renewable ADO Bearer material without guest Azure CLI login.

Git transport continues to use its existing helper, canonical destination,
local policy checks, exact source/base and history-preserving lease. The
observe-only credential is never passed to Git or used for a mutation.
Before transport the native ADO provider independently reads the target base;
it must match the reviewed Git base. After a successful push and Git readback,
the provider independently reads the exact source ref. Success additionally
returns `provider_observed_head` equal to `head` and `observed_head`.

If post-push observation fails or differs, `ok` is false while
`publication_state: pushed` remains true evidence of the completed transport.
Reconcile that same source/PR; do not repeat the push automatically.
Preflight refusal remains `not_pushed`; existing uncertain transport outcomes
remain `unknown`. Unconfirmed credential-helper cleanup retains and propagates
the original ownership exception after a bounded cleanup retry; its
`publication_result` attribute preserves the last transport outcome for the
owning caller. Selected observation credentials cannot reconcile publication
labels: combining this option with an activated publication origin refuses
before pushing. Metadata, readiness, review and merge authentication are
unchanged; read credentials never authorize those effects.

Every worker check then passes `--config <delivered-pr-worker.json>` in
addition to `--workspace`. This explicit local check context works without a
host project registry or an adopted worker project; it does not admit
unmanaged stateful waits or subscriptions. All ordinary receipt, remote and
candidate checks still apply. Target resolution uses the explicit
file's declared `pr.repository` binding before consulting ambient registry
targets; a same-slug registered project cannot replace that delivered policy.
One-shot snapshot/thread reads use the same precedence with explicit config.
Without an explicit file, ordinary ambient resolution is unchanged.
Publication target matching uses the configured
remote's push URL, so an optimized fetch mirror cannot replace the actual
publication destination. Matching includes the provider endpoint (including
the Azure organization), not just the repository slug, and preserves equivalent
secure SSH/HTTPS destinations, including Azure's legacy organization URLs.
Azure path components are normalized individually, preserving encoded path
separators as component data. Public GitHub also accepts its secure
`ssh://git@ssh.github.com:443/...` clone alias; this does not apply to an
enterprise authority, another host/port or an HTTPS URL using the SSH hostname.
Multiple push URLs refuse instead of validating only
one destination of a multi-destination push.
For a Gitea SSH clone whose host, port or repository path differs from the
HTTP endpoint, configure that repository's canonical clone destination as
`pr.publication_checks.ssh_url` (for example,
`git@forge.invalid:example/project.git`). It is an explicit endpoint-specific
binding, preserved by export, not a guessed removal of the HTTP subpath.
Absent that declaration, an SSH path that does not match the full endpoint
refuses. Only secure SSH URLs without password/query data are accepted.
An absent/empty SSH binding preserves existing receipt fingerprints; declaring
or changing a binding invalidates evidence for the previous effective policy.
Missing, malformed or empty explicit configuration, including a non-mapping
`repos` block or repository entry, refuses the read/check
instead of falling back to ambient policy.

## Mandatory publication path

Configured checks run before local `create-pr` and `push-changes` mutation and
again at the PR transport boundary against the candidate being published.
The checked candidate SHA is pinned into the push refspec. Automatic transport
recovery may retry that same candidate as a fast-forward, but does not silently
rewrite/rebase it after review; reconcile and run the checks again instead.
Direct `push-changes` also rechecks its resulting candidate before each push.
Foreign `create-pr --from-branch` without the source workspace refuses when
checks are configured; the caller's unrelated checkout cannot satisfy a target
repository's local receipt.

With `--source-workspace` and `--expected-head`, the reachable-workspace adapter
uses GitHub or Azure DevOps to read exact remote source and target branch tips.
GitHub uses an absolute URL for the selected HTTPS endpoint, including its port,
and existing scoped `gh` credentials to read the exact commit ref. An inherited
API-host override cannot redirect that URL. Explicit tokens override all public
and Enterprise aliases; absent tokens preserve ambient authentication. Missing,
mismatched or malformed refs refuse qualification.
Both tips are fenced before and after the local checks and read again after PR
creation. Immediately before provider PR creation, the selected claimant record
is also revalidated under its short record lock (which is released before the
network call) so a claimant that began finalizing or otherwise became ineligible
during qualification is refused before any create call; if a race still occurs
afterward, the separate post-create reconciliation retains the numbered PR
identity rather than replaying creation. A changed or unreadable post-create
tip retains the PR identity for reconciliation, never automatic recreation.
Local Git state alone is not authoritative remote evidence.

The checks do not replace validation hooks, provider review/merge gates,
repository authority or native approval freshness. A receipt is auditable
self-review evidence, not proof that a human approved the change.
