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
