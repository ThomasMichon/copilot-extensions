# One-shot repository PR sweep

`pr-sweep <owner/repository>` reads a registered repository's complete provider
open-PR census and joins it to worktree observations. It is an on-demand report,
not a watcher, merge decision or claim-settlement command.

Use the exact agent-worktrees command from the session command catalog. Local
mode needs no SSH or fleet service:

```powershell
& '<catalog argv[0]>' pr-sweep example/widgets --json
```

Local discovery combines the adopted-project and repository registries,
including registered source-only repositories. A repository present in both
is scanned once. It reads existing tracking stores without adoption, agent
launch or a new registry. Missing/unreadable stores remain coverage errors,
not evidence of no worktrees; valid stores still contribute their records.
The same registry union feeds `claims find pr` and local reverse-claim lookup.

The GitHub and Gitea inventories use their native paginated provider transports
and each repository's own credential binding. An unavailable scoped credential
or a failed/malformed later page makes the provider inventory unknown, never
zero. On GitHub, account lookup is host-qualified, including registered
Enterprise repositories, and an explicit repository token or that host's
existing CLI credential must pass the selected account's identity check before
the repository census is read. On Gitea, the inventory reads the configured
`pr.api_base` with the repository's configured token and validates pagination
counts (`X-Total-Count` when returned) and PR host/path integrity across pages.
Other providers (such as Azure DevOps) currently report unsupported inventory
capability explicitly. The existing GitHub bulk-completion operation remains
unsupported; this read capability does not enable `pr-merge --all`.

## Inspect and select cells before execution

```powershell
& '<catalog argv[0]>' pr-sweep example/widgets --fleet --list-cells --json
```

This reads configuration only: no provider census, SSH probe or worktree
observation. It lists the exact machine/environment selectors, including
configured unavailable cells. Configuration and `ssh_ready` describe a route,
not current reachability or permission to use it.

`--fleet` uses existing machine topology. `--include MACHINE/ENV` and
`--exclude MACHINE/ENV` repeat; exact excludes win and are applied before cell
execution. Unknown selectors fail before any provider or cell read. Preserve
the operator's existing holds with these selectors; never substitute another
environment, route or owner because a selected cell is unavailable.

Remote calls additionally need the selected cell's **actual absolute catalog
command**, supplied in a caller-owned JSON object:

```json
{
  "worker-a/windows": {
    "command": "C:\\commands\\agent-worktrees.ps1",
    "project": "remote-host-a"
  },
  "worker-b/linux": {
    "command": "/commands/agent-worktrees",
    "project": "remote-host-b"
  }
}
```

These are synthetic paths. Obtain real values from the admitted target's command
catalog, not from PATH, a guessed installation or an installed-payload scan.
`project` is the command owner's registered project on that remote cell,
not the caller's project name. `--commands` is invocation input, not a second
topology registry or a credential store. Missing commands remain visible as
unsupported cells. Alias-only machine entries retain their declared execution
platform; an unknown environment remains unavailable rather than guessed.
Declared profiles without an SSH alias remain visible as unavailable cells.
Selected-machine aliases resolve through the existing topology authority;
another machine or environment is still rejected.
Legacy response hostnames are accepted only when the topology unambiguously
resolves them to that selected machine/environment.

```powershell
& '<catalog argv[0]>' pr-sweep example/widgets --fleet `
  --include worker-a/windows --exclude worker-b/linux `
  --commands .\cell-commands.json --author author-a --json
```

Each selected remote cell uses one existing configured SSH connection and one
batched `claims find pr --repo ... --state all --sweep-observation --json`
read, with first-use provisioning disabled. The established non-launching
claims namespace rejects the observation option on older clients; the caller does not
send an unknown launching verb or retry through another route. This internal
observation option refuses mutating claim actions/options. Ordinary local
`claims find pr` keeps its existing syntax and result envelope.

`--timeout` bounds each caller-owned remote SSH process and its local
descendants; it is not a production deadline change or proof that a failed
remote read completed. Failure remains unknown and is never replayed
automatically. Local observation is synchronous. No installation, login,
service, recurring worker, claim release or global account switch is performed.

## Interpret the result

Version-1 JSON uses schema `copilot-extensions.repository-pr-sweep`.

- `provider` records complete/failed status, authority, observation time and
  the all-author census. `prs: null` means unavailable, not no PRs.
- `cells` records selected, excluded, unavailable, unsupported or failed
  coverage independently of the provider result. `--list-cells` instead
  returns operation `list-cells`, with no PR inventory.
- `prs[].claimants` contains observed unsettled transitive PR claims, with
  original project/root, full IDs and paths. `prs[].candidates` contains only
  tracked metadata; it is not promoted into held-claim or live-owner proof.
- `prs[].signals` contains additive multi-signal attribution matches discovered
  with zero extra provider API calls: Tier-0 local decryption of `enc=` markers
  (`decrypted-identity`, identifying offline/external machines), workflow
  automation markers (`workflow-automation`), local-only Git worktrees and
  local refs (`local-git-worktree` / `local-git-ref`, excluding `refs/remotes/*`
  and optionally including `--match-patch-id` squash-invariant patch-ids),
  exact suffixed codename/root matches (`codename-exact`, `codename-branch-hex`,
  `root-codename-exact`), and commit-session matches (`session-binding`).
- `prs[].ambiguous_matches` isolates bare two-word codename matches lacking
  hex, git, claim, or session corroboration so cross-machine/archived
  collisions never count as definitive attribution (`prs[].attributed`).
- `prs[].decrypted_owner` surfaces the decrypted `enc=` identity payload when
  a local shared identity key is available.
- Remote cell observations execute concurrently (bounded thread pool) while
  preserving deterministic cell ordering in the output. PR-side local Git
  enrichment (`patch_id` and `Copilot-Session` trailers) runs only when the
  local cell is selected and already has the PR's Git objects locally (no
  extra provider API calls); remote-only sweeps still correlate via Tier-0
  `enc=` decryption, claims, tracked records, local worktree HEAD SHAs, and
  suffixed codenames.
- `associations` retains matching non-open claims and candidates separately.
  Not being in an open census does not distinguish merged from closed.
- `summary` reports count, oldest, unclaimed-by-observed-graph count, and
  multi-signal `attributed_open_count` / `unattributed_open_count`.
  `--author` filters metrics/presentation, not the retained all-author census.
  Nullable author/head/title metadata stays explicit. If an author is unknown,
  the author-filtered total and oldest PR are unknown rather than falsely
  definitive; the known-match lower bound and complete all-author count remain
  available.
- `complete` describes observation coverage only. Excluded/unavailable cells,
  unreadable records and unresolved subtrees keep it false. It says nothing
  about review, required CI, native acceptance, process liveness or merge rights.

Root source freshness uses the read cohort's start: rewalking records cached
within the same invocation never renews their timestamps. Provider, source-read,
root and received times remain separate; the report is not an atomic snapshot
across a forge and machines. No timestamp or disappeared row clears a claim.
Historical record aliases use the receiving project's existing record-scoped
locality proof, without rewriting stored machine labels. Descendant traversal
stays within that invocation's admitted machine/environment snapshot.
Mixed historical/current labels resolve only against those admitted records.
Malformed tracked candidates add root-scoped errors without hiding valid peers.
Historical associations and monthly retention belong to the caller's own report,
not this stateless one-shot operation.

### Recorded controller evidence

Local roots and their claim/candidate rows include optional `ownership` version
`1`. This additive response field declares support in the runtime that actually
performed the observation; the outer sweep contract remains version `1`.
Existing readers may ignore it. Its absence on older peers means **not
reported**, not unbound or orphaned; neither upgrade nor rollback requires a
new command, probe or synchronized deployment.

`claim_owner_ref` reports the recorded claim owner, which may change after an
accepted handoff. It is not creation provenance. `origin_session_id` retains
the recorded parent session independently.
`bound_session_id`, `bound_session_state` and `head_revision` describe the
worktree's recorded head. `controllers` reuses the existing explicit-controller
and successor-lineage resolver, retaining each relation's status and lineage.
Each finding additionally reports the controller's recorded `bound_session_id`
and `binding_status`: `current`, `stale`, `ambiguous`, `ended` or `unavailable`.
These fields describe the row's worktree, not a transfer of its held claims.
`controller_metadata_opaque: true` means some controller metadata could not be
interpreted. Parsed findings remain available, but an empty `controllers` list
then cannot prove the worktree has no controllers.

Resolution uses only the already admitted machine/environment records.
Named historical-alias proofs are captured during the source-read cohort and
cached for both controller and claim projection; projection never reopens a
target ledger to resolve an alias.
Session-only references require a unique binding in that snapshot; missing or
foreign targets remain `outside-snapshot`. No session-tree read, remote probe,
backfill or lifecycle write follows a controller reference. Unavailable
controller evidence remains explicit independently of provider census and
claim-graph coverage. `liveness` is always `not-observed`: even a current
recorded session is not proof of a running agent. Receivers validate supplied
ownership data; malformed or unsupported versions fail that cell's observation
without changing provider truth.

Human output presents this evidence beneath each claimant/candidate, including
recorded head, origin, claim owner and controller status. Legacy rows without
the field explicitly say ownership was not reported.

### Ordinary tracked status

`pr-status [worktree-id]` also reports recorded ownership and **every recorded
open PR** for that worktree, even without `--all`. The active PR's existing
provider/flow fields and `--all` history are unchanged. `--no-live` keeps this
view offline; default status still performs its existing active-PR reconciliation
before reading the ownership snapshot. It does not refresh every historical
association or claim that cached open states are a provider census.

The additive `ownership` object declares version `1`, scope `selected-record`,
read time, status (`ok`, `partial`, `unavailable`), source identity, the shared
`binding` evidence above, `open_prs`, `other_prs`, errors, `refresh_commands`
and authority-specific `refresh_routes`.
Open/active records enter `open_prs`; creating, unknown and terminal states
remain in `other_prs`. URLs retain provider authority even when repository
names or PR numbers coincide. An unreadable selected record yields null sets,
not empty ones. Older runtimes may omit the object; that means not reported.
Human status retains this recorded summary when active-PR observation fails,
alongside the original diagnostic and nonzero exit status.

Refresh routes retain each `(authority, repository, provider)` separately. One
strict registry snapshot and the already-loaded active project's configuration
qualify the existing `pr-sweep` command against its provider authority.
Matching uses normalized identities, while commands retain the registered
repository's spelling and select the active `--project` explicitly. Duplicate
normalized registrations remain ambiguous. Foreign project qualification is
deferred to an explicit sweep, not performed during recorded status.
Because `pr-sweep` cannot reproduce a `pr-status --config` override or an
explicit worker-policy binding, those routes are unavailable rather than
advertising a command that silently selects the default forge.
`configured` means the authority matches and the provider supports inventories,
not that credentials or a live request have succeeded. Missing or ambiguous
bindings, unreadable registries, unknown recorded authorities and authority
mismatches (including contradictory provider types) are explicitly `unavailable`,
with no advertised command; they also
make the overall ownership result `partial`. `refresh_commands` contains only
the qualified routes. Two forges sharing a repository slug never become one
purportedly complete refresh route.

This cheap view reads the selected tracking record and deduplicated directly
named controllers through the existing read-only execution identity and
named-record readers. It does not call mutation-oriented owner resolution,
which may recover receiving metadata. Historical aliases that cannot pass this
read-only fence, foreign/missing records and session-only controllers outside
the selected snapshot stay unavailable. Refresh routing does not load any
additional project configuration. It never scans other worktrees or session
trees, performs Git discovery or credential/provider requests, starts a service,
follows another controller's parents, or writes a record. The explicit `pr-sweep`
route refreshes the registered target's
provider census and selected ownership observations; it retains all existing
cell exclusions and account/authority bindings. Discovery grants no custody.

Exit `0` means the requested census and all described cell observations are
complete, `1` preserves a partial result with errors/coverage, `2` means invalid
configuration/arguments, and `130` means cancellation.

Human-readable fields escape terminal controls and bidirectional formatting;
JSON retains the original data using escaped JSON strings. An invalidly encoded
remote response fails only that cell, preserving the remaining coverage reads.
