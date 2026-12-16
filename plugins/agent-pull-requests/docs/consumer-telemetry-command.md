# Optional consumer telemetry command

This is opt-in **source support**, not proof of release or installation.
Finite `agent-pull-requests` CLI runs use the shared
[consumer telemetry command v1](../../../docs/patterns/consumer-telemetry-command.md)
finite-owner admission and the closed `pull_requests.lifecycle.v1` projection.
It does not install a receiver, observability SDK or service.

## Admission

Managed installations read `consumer-telemetry.json` from their validated
installation state root; legacy runs read `consumer-telemetry.json` from the
executing legacy installation root (the custom `--install-dir` / `-InstallDir`
root when installer metadata — `.install-complete.json` plus either
`deploy-manifest.json` or source-application `install-success.json` +
`application.json` — binds `agent-pull-requests` to the running versioned
slot, or `<os-account-profile>/.agent-pull-requests/` from the OS account
profile — ignoring `HOME` / `USERPROFILE` — outside a versioned slot). An
unverified versioned slot, an invalid explicit managed context such as
`COPILOT_EXTENSIONS_CONTEXT`, or an unavailable OS account profile skips
telemetry rather than falling back to the default profile:

```json
{"schema_version": 1, "root": "/absolute/approved/harness"}
```

Use a native absolute path on Windows. The approved root supplies the shared
`.agent-telemetry/config.json` command declaration (and optional gated
`config.local.json`); its receiver command can forward to any operator-chosen
backend (for example, a local JSONL counter, OTLP/Prometheus exporter, or
Grafana ingestion pipeline).

Without `consumer-telemetry.json`, the run is unchanged: an observed verb reads
only that one path and starts no child. Unobserved verbs (`--help`, `--version`,
`serve`, `stop`, `restart`, `watch`, `workspace`, `attention`, `report`,
`master`, `associations`, `attribution`, and `--dry-run` previews on mutating
verbs including `create`, `push`, `update`, `merge`, `complete`, `ready`,
`nudge`, `comment`, and `review`) never look it up. No CLI argument, environment
variable, repository, or current directory selects a root or receiver command.

## What is observed

Each observed invocation (including project-routed `<repo> pull-requests <verb>`
calls) offers exactly **one** closed record after its product work returns, then
drains within the contract's bounded shutdown budget. When `agent-pull-requests`
has an active admitted telemetry route, delegated Worktrees calls carry
`AGENT_WORKTREES_INTERNAL_PR_TELEMETRY_OWNED=1` (separate from
`AGENT_WORKTREES_INTERNAL_PR_PEER=1`), suppressing Worktrees' duplicate PR
lifecycle offer while still allowing Worktrees to drain its independent
`hook.lifecycle.v1` journal. Upgrade orders: upgrading Worktrees before
Pull Requests preserves Worktrees PR records until Pull Requests also admits a
route; upgrading Pull Requests before Worktrees can emit from both sources when
both routes are enabled until Worktrees updates. Receiver absence, failure,
or refusal never alters command output or exit status.

- `source`: `"agent-pull-requests"`
- `source_schema`: `"pull_requests.lifecycle.v1"`
- `kind`: `"pr"`
- `action`: closed enum emitted by the CLI (`create`, `push`, `update`, `merge`,
  `ready`, `nudge`, `complete`, `comment`, `review`, `abandon`, `status`,
  `checks`, `list`, `wait`, `cursor`, `diff`, `threads`, `set`, `research`,
  `bar`, `rounds`; `label` is also admitted by the shared schema but not
  currently emitted by the CLI)
- `outcome`: `"success"` (exit 0) or `"failure"` (nonzero)
- `reason`: `"none"` (success), `"interrupted"` (Ctrl-C / exit 130), or `"other"`
- `duration_ms`: monotonic elapsed milliseconds

Repository names, PR numbers, titles, bodies, URLs, paths, command lines, and
error text are never offered.

## Support discovery

The installed package carries
`agent_pull_requests/metadata/consumer-telemetry-contract.json`, advertising
`consumer-telemetry-command` version 1 over `command-jsonl-v1` with
`pull_requests.lifecycle.v1`.
