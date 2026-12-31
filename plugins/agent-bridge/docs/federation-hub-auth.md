# Federation hub caller credentials

`agent-bridge hub --credentials-stdin` accepts one UTF-8 JSON record from a
private pipe attached by the credential-owning launcher. It must not be used
with a terminal, credential-bearing shell arguments, environment variables,
or a credential file. Terminate the record with a newline or close the write
end of the pipe before waiting for readiness. Otherwise the hub is still
waiting for the record to finish and has not started listening.

The record contains a `caller_tokens` object keyed by local principal name,
plus `spoke_token`, `spoke_tokens` (keyed by spoke ID), or both. Each caller
entry must be nonempty and distinct from other callers and all spoke
credentials. The hub rejects malformed input before binding a listener and
never includes the record in diagnostics. It refuses to combine stdin
admission with the legacy token flags or environment variables.

Remove or replace a named caller entry in the launcher's input and restart
the hub through its supported lifecycle to revoke that credential without
changing other callers. The hub does not dynamically reload a credential
record. Existing launches without `--credentials-stdin` retain their
single-caller inputs.

See the [Agent Bridge overview](../README.md) for runtime and deployment
references. The launcher's credential service must authorize the hub's
credential scope before delivering the record; this option is a consumption
interface, not a way to gain Vault access.

## Enroll one spoke through its configuration owner

Create a reviewed YAML file containing the spoke stanza itself, not the root
`federation:` mapping. Set an `endpoint` with verified HTTPS or WSS, an
explicit `spoke_id`, and `token_command` as an argument list. The trusted
command should resolve a credential from its owner at runtime; store only
its reference, never a secret argument, an inline token or a token
environment variable.

Run `agent-bridge config federation --file spoke.yaml --dry-run` to preview
(also the default), then repeat with `--apply` to enroll. The command
preserves unrelated configuration and refuses to replace a different enrollment. It
does not run the credential command or restart the daemon. After verifying
the installed version and reviewing readiness, use the normal Bridge
service lifecycle to load the new configuration. To roll back, add
`--remove` with the same file, preview and apply, then converge the service
through its normal lifecycle. Removal refuses if the enrollment has changed.

## Snapshot completeness

The spoke observes only its local configuration, worktree sources, managed
sessions, and live registration owner. It does not run fleet discovery to
build a federation snapshot. Registered local repositories can supply
worktree inventory without becoming spawn agents. Inventory freshness remains a separate advisory
signal and is not proof that cached membership is current.

Peers negotiate `collection_snapshots: 1` in the federation hello. A
negotiated snapshot identifies each collection as `complete` or `incomplete`.
The hub replaces only complete collections; an incomplete one preserves its
last same-epoch data and reports incomplete in the spoke summary. When some
local worktree sources are incomplete, the spoke sends fresh rows from the
other local sources as upsert deltas. It does not remove a row or change an
existing worktree ID's path until a complete observation. A newly connected
scope starts incomplete until it supplies its first observation.
An authenticated epoch change still withdraws the previous epoch's ownership.
An older hub gets the legacy complete snapshot or existing state deltas for
healthy collections and confirmed worktree rows; it never receives a partial
replacement frame and cannot expose the new completeness indicators. During partial legacy
publication, a bounded same-epoch set of observed removals is replayed on
reconnect or queue overflow. The spoke resumes replay in batches as queue
space becomes available rather than restarting it. A complete legacy snapshot reconciles any
remaining removals.

## Hub-to-spoke fleet reflection enrollment and rollback

Hub-to-spoke fleet reflection (`fleet_bridge_reflection: 1`) lets enrolled spokes
serve `GET /api/v1/bridges?fleet=true`, `agent-bridge list --fleet`, and
`agent-worktrees fleet --json` turn-evidence lookups from a warm local mirror
with zero SSH fan-out.

### 1. Authorize reflection on the hub (fail-closed)

Configure the hub launcher with dedicated per-spoke credentials (`spoke_tokens`
in the `--credentials-stdin` record) and pass repeatable `--reflection-spoke`
flags (or a comma-separated `AGENT_BRIDGE_HUB_REFLECTION_SPOKES` environment
variable):

```bash
agent-bridge hub \
  --credentials-stdin \
  --reflection-spoke spoke-alpha-windows \
  --reflection-spoke spoke-beta-linux
```

Security invariants:
- `--reflection-spoke` / `AGENT_BRIDGE_HUB_REFLECTION_SPOKES` requires dedicated
  per-spoke `spoke_tokens`. A shared `spoke_token` is never accepted for named
  reflection authorization unless `--reflection-allow-all-spokes` (or
  `AGENT_BRIDGE_HUB_REFLECTION_ALLOW_ALL_SPOKES=1`) is explicitly set.
- Reflection is negotiated only on authenticated WebSocket connections; it is
  omitted on HTTP/SSE fallback.
- A spoke that does not request `reflect_fleet_bridges: true` receives zero
  reflection traffic.

### 2. Enroll a spoke (preview, apply, restart)

Write a reviewed `spoke.yaml` containing the spoke stanza (not the root
`federation:` key), including `reflect_fleet_bridges: true`:

```yaml
endpoint: wss://gateway.example.internal/federation
spoke_id: spoke-alpha-windows
machine: alpha
environment: windows
reflect_fleet_bridges: true
token_command:
  - credential-helper
  - get
  - federation-spoke-alpha
```

Preview and apply through the configuration owner, then restart the Bridge
service through its normal lifecycle:

```bash
agent-bridge config federation --file spoke.yaml --dry-run
agent-bridge config federation --file spoke.yaml --apply
# Restart the local agent-bridge service via its normal service lifecycle.
```

### 3. Verify reflection health (read-only)

Confirm the spoke negotiated `fleet_bridge_reflection` and serves zero-SSH fleet
discovery from its local mirror (checking `federation_feed.state == "ready"` and
`federation_feed.ssh_probes == 0` in the JSON output, or `GET
/api/v1/federation/status` on the local daemon):

```bash
agent-bridge list --fleet --transport federation --json
agent-worktrees fleet --json
```

When the local reflection mirror is unavailable or disconnected, `--transport
federation` and reflection-enabled `auto` fail closed rather than silently
falling back to SSH. Pass `--transport ssh` explicitly if emergency SSH
fallback is required.

### 4. Roll back cleanly

- **Disable reflection on one spoke while keeping upward push:** because
  `agent-bridge config federation` refuses to overwrite a different enrollment
  in place, first remove the existing enrollment with the **original matching**
  `spoke.yaml`, then apply a replacement `spoke-push-only.yaml` with
  `reflect_fleet_bridges: false`, and restart the spoke service:

  ```bash
  agent-bridge config federation --file spoke.yaml --remove --dry-run
  agent-bridge config federation --file spoke.yaml --remove --apply
  agent-bridge config federation --file spoke-push-only.yaml --dry-run
  agent-bridge config federation --file spoke-push-only.yaml --apply
  ```

- **Unenroll a spoke completely:** preview and apply removal with the original
  matching enrollment file, then restart the spoke service:

  ```bash
  agent-bridge config federation --file spoke.yaml --remove --dry-run
  agent-bridge config federation --file spoke.yaml --remove --apply
  ```

- **Revoke hub authorization:** remove the spoke ID from `--reflection-spoke` /
  `AGENT_BRIDGE_HUB_REFLECTION_SPOKES` (ensuring `--reflection-allow-all-spokes`
  / `AGENT_BRIDGE_HUB_REFLECTION_ALLOW_ALL_SPOKES` is not set, as allow-all
  takes precedence over the named allowlist), or remove its dedicated entry from
  `spoke_tokens` in the launcher's `--credentials-stdin` record, then restart
  the hub through its supported lifecycle.

