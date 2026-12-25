# Declarative webhook-to-action relay

`agent-pull-requests` supports an opt-in, declarative webhook-to-action relay
(`agent-pull-requests.webhook-relay/v1`) for forwarding HMAC-verified inbound
forge webhooks (GitHub or Gitea) into outbound `repository_dispatch` or
`workflow_dispatch` workflow triggers on public or private repositories.

This solves workflows where an external or automated actor's review event
cannot trigger a downstream Actions workflow directly (for example, when a
platform holds workflow runs triggered by a bot actor), allowing an
independent webhook listener to verify the event and emit a scoped dispatch
under an explicitly configured credential.

## Security and operational boundaries

- **Verified ingress and explicit repository binding:** Relay rules run only
  after constant-time HMAC-SHA256 verification (`X-Hub-Signature-256` and/or
  `X-Gitea-Signature`) succeeds on `POST /v1/webhooks/<target>`. Every rule
  requires an explicit `match.repository` (`owner/repo`) so a shared webhook
  secret cannot be abused to redirect deliveries across targets.
- **Separate credential authority:** Relay rules never inherit ambient shell
  tokens or read-only PR observation credentials. Each live rule declares its
  own absolute `credential_command` argv (or an embedded host supplies an
  explicit token provider).
- **Strict egress transport:** Outbound HTTP requests enforce HTTPS with
  TLS 1.2+, refuse redirects, ignore ambient proxy environment variables, and
  enforce per-rule timeouts.
- **Bounded, non-blocking execution:** Rule evaluation and admission run
  in-memory without blocking the webhook HTTP response. Dispatches run on a
  bounded background worker pool with delivery-ID deduplication, per-PR/head
  cooldown coalescing, per-rule per-minute rate limits, and queue backpressure.

## Configuration schema (`agent-pull-requests.webhook-relay/v1`)

Pass an absolute JSON or YAML file to `agent-pull-requests-service serve-master`
via `--webhook-relay-config <path>`, or load it programmatically via
`agent_pull_requests.webhook_relay.load_webhook_relay_config`.

```json
{
  "schema": "agent-pull-requests.webhook-relay/v1",
  "version": 1,
  "max_concurrent_dispatches": 4,
  "max_queue_size": 64,
  "rules": [
    {
      "id": "review-submitted-dispatch",
      "target": "example-repo",
      "enabled": true,
      "match": {
        "event": "pull_request_review",
        "actions": ["submitted"],
        "actors": ["copilot-pull-request-reviewer[bot]"],
        "review_states": ["approved", "commented"],
        "base_branches": ["dev"],
        "repository": "owner/example-repo"
      },
      "dispatch": {
        "provider": "github",
        "kind": "repository_dispatch",
        "repository": "owner/example-repo",
        "api_base": "https://api.github.com",
        "event_type": "maintainer-approval-review-submitted",
        "payload_fields": ["pull_request_number", "head_sha"],
        "credential_command": ["/usr/local/bin/fetch-dispatch-token"],
        "auth_scheme": "auto",
        "timeout_seconds": 10.0,
        "cooldown_seconds": 15.0,
        "max_dispatches_per_minute": 20,
        "dry_run": false
      }
    }
  ]
}
```

### Supported dispatch kinds and providers

| Provider | Kind | Endpoint | Default auth scheme |
|---|---|---|---|
| `github` | `repository_dispatch` | `POST {api_base}/repos/{owner}/{repo}/dispatches` | `bearer` |
| `github` | `workflow_dispatch` | `POST {api_base}/repos/{owner}/{repo}/actions/workflows/{workflow_id}/dispatches` | `bearer` |
| `gitea` | `workflow_dispatch` | `POST {api_base}/repos/{owner}/{repo}/actions/workflows/{workflow_id}/dispatches` | `token` |
| `gitea` | `repository_dispatch` | `POST {api_base}/repos/{owner}/{repo}/dispatches` | `token` |

### Supported `payload_fields`

`pull_request_number`, `head_sha`, `review_commit_id`, `base_ref`,
`review_state`, `review_id`, `actor`, `event`, `action`, `delivery_id`,
`repository`. Combined with `static_payload`, top-level properties are capped
at 10 to satisfy GitHub's `repository_dispatch` `client_payload` limit. For
`workflow_dispatch`, values are stringified into `inputs`. `head_sha` reflects
`pull_request.head.sha` (falling back to `review.commit_id` only when absent);
use `review_commit_id` when a receiver specifically needs the reviewed commit.

### `credential_command` output

The command must exit 0 and write either a raw printable token or a JSON
object containing a string `"token"` field to stdout.
