# Central cached read: source slice

The central cached-read components are opt-in and not connected to the
installed daemon, CLI, or Gateway. Existing local reads and the
[federated account-source relay](federated-relay.md) are unchanged. No
consumer can opt a machine in through a repository or a request.

- A local owner can explicitly compose `CentralReadClient` with one trusted
  `Enrollment` and a provider for one protected `MachineIdentity` slot.
  `LOCAL` means the binding is not enrolled; it is the only result that
  permits ordinary local routing. A configured binding stays reserved if
  remote reads are disabled. The owner must enforce caller and destination
  admission before calling the client.
- `CentralReadBroker` admits one fixed `POST /vault/v1/cache/read`. Its owner
  supplies identity verification and a binding mapped to one canonical
  protected cache field. The request names only an opaque binding and a
  correlation ID. The broker intersects the authenticated machine grant
  with that binding and never unlocks the database, reads on a miss, or
  falls back to legacy credentials. One successful field is bounded by its
  UTF-8 byte length, not an ASCII-only restriction.
- Both interfaces require an audit sink for issuance. Events contain
  outcome codes and bounded correlation metadata, not request credentials,
  reply values, selectors, origins, or raw exceptions. An owner supplies
  the audit sink's protected retention and service metadata.

The transport seam assumes that the owner enforces the exact HTTPS origin,
private ingress, TLS verification, request and response size bounds, no
redirects or proxy overrides, and a finite time budget. Raw HTTP framing
and serialization are not part of this slice. A temporary-unavailable
reply must confirm current offline permission, identity, generation,
policy, and the same identity expiry as the backup. A separately
allowlisted connection-availability failure before any response can use
an existing lease but cannot attest to a grant change. Untyped HTTP
errors, partial replies, TLS failures, bad versions,
wrong scope, replays, and older revisions in the observing owner do not
permit backup.

`ProtectedBackup` uses a separate collection inside the existing owner-protected
cache. It never imports legacy records or uses the Windows machine-scope
fallback copy. A successful audited online read
can create a backup only if both the server grant and local enrollment
permit it. The deadline is bounded by the service record and identity
expiry, the server lease, and the local maximum since the online read. A
correlated reply uses the broker's fractional timestamp to bound skew
against the entire request interval. The local safety budget is two
seconds; broker deadlines are checked at the fast edge of that bound
so rounding and transit do not extend availability. Qualified elapsed time
counted from before transport floors the receipt and delivery clocks; a
wall-clock correction cannot hide time spent waiting for the reply.
Neither fallback nor reconnect attempts renew it. Definitive denial or an
authoritative miss replaces the replica with a fence; a failed fence
blocks offline issuance for that owner without blocking authorized
online reads. An in-memory witness for the latest delivery and a
sleep-inclusive clock are required, so offline reads fail closed after
owner restart, clock rollback, or loss of the protected cache. The default
elapsed clock uses Linux boot time. Without a qualified sleep-inclusive
clock (including on Windows and macOS unless the owner supplies one),
enrolled reads refuse before transport. Loss of the clock during a read
also prevents delivery. Unenrolled routes retain existing local behavior.

The integration tests exercise the owner-to-broker contract using a
synthetic machine and cache field, injected transport and clocks, and
isolated caches. Native transport, owner configuration and IPC wiring,
identity enrollment, and production ingress are prerequisite follow-up
work, not activation steps for this slice.
