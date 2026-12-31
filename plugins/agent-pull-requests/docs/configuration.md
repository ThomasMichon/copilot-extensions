# Pull Requests configuration

This plugin has **no independent preferences YAML or second PR-policy store**.
Its native CLI delegates provider, target identity, repository PR policy and
account selection to Worktrees' existing owner. See the complete
[Worktrees configuration reference](../../agent-worktrees/docs/config-reference.md)
and the canonical [native CLI adapter](../src/agent_pull_requests/native_cli.py).

The optional workspace observer has one separate **connection-data** record,
`workspace-client-profiles.json`; it is not PR policy or a credential store.
Its exact format and selection are documented under
[read-only client profiles](workspace-tools.md#read-only-client-profiles).
Reading a profile never creates configuration or adopts a service.

## Files, fields and precedence

| Surface | Fields / types / defaults | Owner and scope |
|---|---|---|
| Target selection | `--repo owner/repository` string and PR number integer; explicit CLI target required where the command requires it | Invocation selector, not a configuration layer or a checkout basename. |
| Provider / PR policy | `pr` mapping, provider, base branch, strategy, fork, roles, merge/review, publication and source-attribution families | Exact field/default/required/alias tables are in the Worktrees reference's PR section. Native repository vetoes remain independent of ordinary preference order. |
| Repository/account identity | Registered remote, provider/account mapping, installation cell and qualified project identity | Worktrees registry and repository-policy owners, never inferred from a watch subscription. |
| Read/review request | Versioned request/envelope schema, target, evidence/source references, workspace and review-intent fields | [Owner-read API](../src/agent_pull_requests/owner_read.py), [review intent](../src/agent_pull_requests/review_intent.py), and [review workspace](../src/agent_pull_requests/review_workspace.py); not human preference files. |
| Watch subscription and replay | Subscription IDs, selection, cursor, lifetime/custody, withdrawal, replay and delivery records | [Watch contract](../src/agent_pull_requests/watch_contract.py); durable state, **not** preferences and never a knowledge graft. |
| Workspace client connection | Strict v1 `workspace-client-profiles.json`, selected only by `workspace --client-profile NAME` | Existing application configuration root, or validated installation-cell state root; external credential references and exact service/replay/workspace expectations, not authority. |
| Declarative webhook relay | Optional `agent-pull-requests.webhook-relay/v1` rules (`--webhook-relay-config`) | [Webhook relay](webhook-relay.md); opt-in HMAC-verified webhook-to-action dispatch with separate per-rule `credential_command`, never inheriting observation credentials. |
| PR policy observation | Optional `pr.observation` (`requirements`, `policy_rules`, `policy_extensions`) | [Pluggable PR policy rules and extensions](#pluggable-pr-policy-rules-and-extensions-probservation); declarative check classification and trusted external JSON policy extensions (`agent-pull-requests.policy-extension/v1`). |

Ordinary Worktrees preferences use defaults → repository base + bound
knowledge → machine → exact repository+machine. The Pull Requests adapter
does not copy that configuration, discover another binding, or promote a
higher ordinary preference into merge/review/credential authority. A
checkout-free target retains the provider's registered target/policy reader.

## Validation, selectors and application

Command-specific required arguments and types come from
[`__main__.py`](../src/agent_pull_requests/__main__.py) and
[`native_command.py`](../src/agent_pull_requests/native_command.py).
CLI/environment selectors retain their existing meaning; a read request's
target is not the execution repository. Unknown request fields, malformed
identities, unsupported schemas and missing required target data follow their
native strict API validators. Native policy mappings retain recursive merge,
atomic ordinary lists/scalars/null, aliases and migration rules documented by
their owner; this plugin adds no alias or null interpretation.

Each command reacquires its native target/provider configuration. Running
watch state does not become a hot-reloaded preference source. Missing optional
layers preserve defaults; explicit binding/cell/account failures remain errors,
never ambient-account fallback. Configuration reads do not install, start a
watch, fetch a credential, mutate a provider or transfer custody.

Keep tokens, personal watch state, review evidence and private source links
outside shareable configuration examples. Installation manifests/receipts and
runtime selection are governed by the installation owner, not by PR preferences.
## Native provider token command

The native driver executes a configured `pr.token_command` as shell text
(`cmd.exe` on Windows, `/bin/sh` on POSIX). Quote arguments for the selected
shell and return only the token on stdout. The driver refuses empty output,
stdout larger than 16 KiB, and unsuccessful commands without logging their
output.

## Opt-in shadow-only write fencing (`pr.shadow_only` / `AGENT_PULL_REQUESTS_SHADOW_ONLY`)

Shadow-only mode is an opt-in, **default-off** (`false`) write fence that works
across **GitHub, Gitea, and Azure DevOps**. When enabled, read-only operations
continue normally, while outbound provider mutations fail closed with error code
`shadow_only_mutation_blocked` before credential resolution, network I/O, or
operation-ID ledger consumption.

Enable shadow-only mode through any of three controls (all default to `false`):

- **Per-repository config:** set `pr.shadow_only: true` in repository or
  machine-local Worktrees PR configuration to fence one repository while other
  repositories on the same host publish live writes. Non-boolean values are
  rejected with a `ValueError`.
- **Environment variable:** set `AGENT_PULL_REQUESTS_SHADOW_ONLY` to a truthy
  value (any non-empty value other than `0`, `false`, `no`, or `off`) to fence
  all providers for the process.
- **Explicit API parameter:** pass `shadow_only=True` to protocol drivers
  (`GitHubProtocolDriver`, `GiteaProtocolDriver`, `AzureDevOpsProtocolDriver`),
  mutating driver methods (`post_comment`, `submit_review`), or
  `execute_review(...)`.

## Pluggable PR policy rules and extensions (`pr.observation`)

Repositories and downstream harness plugins can customize PR check and policy
observation across GitHub, Gitea, and Azure DevOps under `pr.observation` in
Worktrees PR configuration without embedding proprietary rules in
`agent-pull-requests`.

### Fields and defaults

| Key | Type | Default | Meaning |
|---|---|---|---|
| `pr.observation.requirements` | mapping | `{}` | Arbitrary secret-free policy parameters forwarded to extensions and echoed in `policy_summary.requirements`. |
| `pr.observation.policy_rules` | list[object] | `[]` | Declarative check/policy classifiers evaluated in order (first match wins). Each rule requires `kind` (`human` \| `composite` \| `informational` \| `advisory` \| `blocking`, plus Worktrees' `agent`) and at least one selector (`name`, `policy_id`, `context_name`, `context_genre`, `policy_type`), plus optional `label`. |
| `pr.observation.policy_extensions` | list[object] | `[]` | Executable policy extensions. Each entry accepts `name` (string, defaults to `extension-N`), `command` (required non-empty list of non-empty argv strings executed directly without a shell), `timeout_s` (number, default `10.0`, clamped to `[0.5, 60.0]`), `required` (bool, default `false`), and optional `env` (bounded string-to-string mapping merged before secret stripping). |

### Precedence, provenance, and command trust

`pr.observation` follows Worktrees PR config layering (`global` → `registry` →
`inrepo` / `inrepo-committed` → `related` → `project` / machine-local
`repos.<name>.pr`). The `observation` mapping merges keys across layers while
`policy_rules` and `policy_extensions` lists replace atomically when set by a
higher layer.

Trust for `pr.observation.policy_extensions` is tracked by the **provenance of
the layer that defined `policy_extensions`**, not merely the last-applied `pr`
layer:

- Trusted layers (`global`, `registry`, `related`, `project`, `machine-local`,
  `control-plane`, `plugin`) remain trusted even if an in-repo overlay sets
  unrelated `pr` keys (such as `pr.strategy`) or declarative
  `pr.observation.policy_rules`.
- Extensions whose effective provenance is untrusted in-repo config (`inrepo`
  or `inrepo-committed`) are refused fail-closed unless
  `AGENT_PULL_REQUESTS_ALLOW_INREPO_POLICY_EXTENSIONS=1` (also accepts `true`,
  `yes`, or `on`) is explicitly set in the environment.

### Runtime isolation and fail-closed guarantees

- **Single deadline and process-tree containment:** Extensions execute through
  `agent_procutil`'s caller-owned process-tree runner. One wall-clock deadline
  (`timeout_s`) covers stdin delivery and process completion, and the full
  process tree (including descendants that inherit stdout/stderr pipes) is
  terminated and cleaned up within a bounded reserve.
- **Bounded output:** Stdout is capped at `524288` bytes (512 KiB) and stderr
  at `65536` bytes (64 KiB).
- **Sanitized environment:** Credential variables (`GH_TOKEN`,
  `GH_ENTERPRISE_TOKEN`, `GITHUB_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`,
  `GITEA_TOKEN`, `AZURE_DEVOPS_EXT_PAT`, `SYSTEM_ACCESSTOKEN`,
  `AGENT_VAULT_PASSWORD`, `AGENT_VAULT_TOKEN`, their `_*` prefixed variants,
  and any repository-configured `pr.token_env`) are stripped before launching
  the extension subprocess.
- **Fail-closed errors:** Refused, malformed, missing, timed-out, oversized,
  non-zero-exit, or invalid-JSON extensions record entries in
  `policy_summary.extension_errors` and prevent
  `policy_summary.only_human_gates_remaining` from reporting `true`.

### Extension JSON protocol (`agent-pull-requests.policy-extension/v1`)

Both `checks` and `bundle` evaluate configured rules and extensions once at the
shared checks-read boundary and supply a secret-free JSON object on stdin:

```json
{
  "schema": "agent-pull-requests.policy-extension/v1",
  "repo": "example-org/example-app",
  "number": 42,
  "provider": "github",
  "head_sha": "0123456789abcdef0123456789abcdef01234567",
  "state": "pending",
  "checks": [],
  "requirements": {"minimum_approvals": 1},
  "reviewers": [{"login": "reviewer-a", "state": "APPROVED"}],
  "status": {"state": "OPEN", "isDraft": false, "author": "author-a"}
}
```

The extension must write one UTF-8 JSON object to stdout with optional keys:

- `classifications`: list of `{"name": "<check-name>", "kind": "<policy-kind>"}`
  objects that reclassify matching checks before summary partitioning.
- `gates`: list of objects, each requiring boolean `satisfied` and optionally
  `id`, `name`, `kind` (for example `human`, `approval`, `compliance`,
  `advisory`, `informational`, `blocking`), `is_blocking`, `summary`/`reason`,
  and `details_url`.
- `barriers`: list of objects, each requiring boolean `active` and optionally
  `id` and `summary`. Any active barrier prevents
  `only_human_gates_remaining` from reporting `true`.
- `warnings`: list of strings surfaced as `"[<extension-name>] <warning>"`.

`bundle --json` preserves the full `checks.policy_summary` object. `checks`
projects `extension_errors` (`kind: "policy_extension_error"`), active
`barriers` (`kind: "policy_barrier"`), and `extension_gates`
(`kind: "policy_gate"`, with `policy_kind`, `satisfied`, and `is_blocking`) as
synthetic rows even when a PR has no native checks.

### Example (trusted machine-local or related-repo config)

```yaml
pr:
  observation:
    requirements:
      minimum_approvals: 1
      non_author: true
    policy_rules:
      - context_genre: example-policy-service
        context_name: Compliance Aggregator
        kind: composite
      - name: Human Sign-Off
        kind: human
      - name: Advisory Size Check
        kind: advisory
    policy_extensions:
      - name: approval-gate
        command: ["python3", "/path/to/approval_gate.py"]
        timeout_s: 10
```

Minimal extension script reading stdin and writing a `gates` response:

```python
import json, sys

snapshot = json.load(sys.stdin)
author = (snapshot.get("status") or {}).get("author", "")
approvals = [
    r for r in snapshot.get("reviewers", [])
    if str(r.get("state", "")).upper() == "APPROVED" and r.get("login") != author
]
min_needed = int(snapshot.get("requirements", {}).get("minimum_approvals", 1))
json.dump(
    {
        "gates": [
            {
                "id": "non-author-approval",
                "kind": "human",
                "satisfied": len(approvals) >= min_needed,
                "summary": f"{len(approvals)}/{min_needed} non-author approvals",
            }
        ]
    },
    sys.stdout,
)
```

## PR state caching

Standalone PR read commands (`status`, `checks`, `threads`, `diff`, `file`, and
`bundle`) share an in-memory and on-disk PR state cache (mediated by the local
watch daemon when running) under an owner-private `pr-cache/` directory inside
the plugin's state root. The cache never stores credentials, tokens, or
authorization headers.

- **Mutable facets (`status`, `checks`, `threads`):** cached with a bounded TTL
  (default `30` seconds) and generation-qualified records. Refreshed thread
  reads attach an `incremental_delta` summary (`new_thread_ids`,
  `updated_thread_ids`, `unchanged_thread_count`).
- **Immutable revision artifacts (`diff`, `file`, `merge_base`):** keyed by
  exact commit SHAs and request bounds (default 24-hour retention) and reused
  directly across repeated reads of the same revision.
- **Environment controls:**
  - `AGENT_PULL_REQUESTS_PR_CACHE_TTL_S`: override the mutable-facet TTL in
    seconds (forwarded to daemon reads; `0` disables serving cached mutable
    entries).
  - `AGENT_PULL_REQUESTS_DISABLE_PR_CACHE`: set to `1`, `true`, `yes`, or `on`
    to bypass PR state cache reads and writes completely.
- **Forced-refresh CLI flags:** pass `--refresh` on `bundle` and `file` (or
  `--direct` on `status` and `wait`) to bypass cached PR state and query the
  forge live.
- **Automatic write invalidation:** local PR mutations (`push`, `update`,
  `ready`, `nudge`, `comment`, `review`, `resolve-thread`, `reopen-thread`,
  `close`, `abandon`, and `status --resolve-threads`) immediately invalidate
  mutable cached facets at confirmed write boundaries while preserving
  immutable revision-bound artifacts.

## GitHub REST request budgeting and ETag caching

Standalone GitHub REST v3 requests routed through `GitHubProtocolDriver._rest`
(including `poll_pull_rest` and `standalone_rest_poll_pull`) share a
process-local, per-credential request budget and bounded LRU conditional ETag
cache (`github_rest_budget.py`).

- **Identity and endpoint isolation:** buckets and ETag entries are keyed by
  canonical REST base URL plus a SHA-256 fingerprint of `(auth_kind, account,
  token)`. Raw tokens and `Authorization` headers are never stored or reported.
  Active buckets are bounded by `max_identities` (default `64`); once all slots
  are active, additional identities defer rather than evicting live quota state.
- **Conditional ETag GETs (`304 Not Modified`):** cached `GET` responses send
  `If-None-Match` and serve deep-copied cached payloads on `304` without
  charging the local rolling window. Caller-supplied conditional headers are
  passed through unchanged without synthesizing `200` and are also excluded from
  local charging on `304`. Uncacheable `200`s, `401`/`403`/`404`/`410`
  responses, and `2xx` mutations invalidate affected PR cache entries.
- **Watch reserve and deferral:** non-watch reads (`lane="read"`) defer with
  `RestBudgetExceededError` (`reason="watch_reserve_protected"`, HTTP `429`,
  transient) before consuming the configured watch reserve, preserving remaining
  capacity for `lane="watch"` polling reads. Independent mutations honor active
  provider cooldowns while post-commit follow-ups (label attachment after PR
  creation, branch deletion after merge) preserve the primary write result.
- **Rate-limit cooldown recovery:** HTTP `429` and rate-limit `403` responses
  record a monotonic cooldown from `Retry-After` or primary
  `X-RateLimit-Remaining: 0` + `X-RateLimit-Reset` without evicting valid
  cached credentials or cached ETags. Plain permission `403` responses are not
  classified as rate-limit cooldowns.
- **Environment controls:**
  - `AGENT_PULL_REQUESTS_GITHUB_REST_BUDGET`: rolling 1-hour local request cap
    per identity (default `5000`; invalid values fall back to the default).
  - `AGENT_PULL_REQUESTS_GITHUB_REST_WATCH_RESERVE`: requests reserved for
    `lane="watch"` reads (default `500`, clamped below both local and observed
    server limits).
- **Daemon status reporting:** `WatchDaemon.status()` and `health` include a
  `github_rest_budget` object (`protocol: "agent-pull-requests.github-rest-budget/v1"`,
  `scope: "process-local-per-credential-rest"`, `covers: "github_protocol_driver._rest"`).
  Before any REST call runs, `observed` is `false` and server-header fields
  (`server_limit`, `server_remaining`, `server_reset_at`) remain `null`.

