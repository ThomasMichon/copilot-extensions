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
