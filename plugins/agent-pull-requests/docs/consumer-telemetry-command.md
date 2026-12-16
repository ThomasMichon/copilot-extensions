# Optional consumer telemetry command

This is opt-in **source support**, not proof of release or installation.
Finite `agent-pull-requests` CLI runs use the shared
[consumer telemetry command v1](../../../docs/patterns/consumer-telemetry-command.md)
finite-owner admission and the closed `pull_requests.lifecycle.v1` projection.
It does not install a receiver, observability SDK or service.

## Admission

The machine owner may place `consumer-telemetry.json` in `~/.agent-pull-requests`:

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
verbs) never look it up. No CLI argument, environment variable, repository, or
current directory selects a root or receiver command.

## What is observed

Each observed invocation (including project-routed `<repo> pull-requests <verb>`
calls) offers exactly **one** closed record after its product work returns, then
drains within the contract's bounded shutdown budget. Receiver absence, failure,
or refusal never alters command output or exit status.

- `source`: `"agent-pull-requests"`
- `source_schema`: `"pull_requests.lifecycle.v1"`
- `kind`: `"pr"`
- `action`: closed enum (`create`, `push`, `update`, `merge`, `ready`, `nudge`,
  `complete`, `comment`, `review`, `abandon`, `label`, `status`, `checks`,
  `list`, `wait`, `cursor`, `diff`, `threads`, `set`, `research`, `bar`,
  `rounds`)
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
