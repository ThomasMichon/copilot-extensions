# Push source freshness through Bridge federation

[Back to the effort](README.md)

## Contract

Reuse the admitted federation spoke, authenticated hub and its existing
bounded fleet event log. A subscriber attaches to the hub, not each remote
machine. An unenrolled, disconnected or older spoke does not count as a
fresh source. This does not enroll machines, replace SSH routing or expand
the authorization of an existing federation caller.

Negotiate `inventory_freshness: 1` in the existing Hello/Ack. Only a
negotiated spoke sends an `inventory_freshness` state delta; its key is
the spoke itself and its item replaces the previous local snapshot.
Use the same `/delta` path in HTTP fallback and the same authenticated
state-delta ingress over WebSocket. Validate the admitted spoke/epoch,
increasing publication revision, bounded payload and known state enums.
Unknown capabilities leave old talkers and listeners on their current wire
contract.

Publish only local source evidence (name, authority, freshness, health,
remaining validity) and the existing qualified activity coverage state.
Do not include routes, session content, permissions, paths or credentials.
Transport heartbeat and native liveness are different facts. A heartbeat
does not renew the observation. The spoke uses the same local-only evidence
as the reviewed list, never a fleet listing or remote discovery as its
source. A missing, unsupported or superseded local publication is unknown,
not a zero-row inventory.

## Producer and delivery

Run the producer only on an already opted-in federation spoke. Reuse its
connection, publisher wake and cadence. Produce an initial local snapshot,
then coalesce source updates and lifecycle changes; renew through the existing
bounded local-only observation owner when the evidence needs refreshing.
Keep one observation in flight per spoke and schedule no new SSH reads.
Do not gate freshness publication on a separate legacy broad snapshot being
complete, and do not make a freshness subscriber start any producer or wake
any remote service. An absent/old owner remains explicitly unconfirmed.

Deliver complete replacement events for a spoke rather than patching its
source map. A newer authenticated epoch starts unconfirmed and excludes prior
publication revisions. Disconnection/staleness withdraws current coverage.
On reconnect the producer pushes current evidence without renewing any
cached native lease. The reported state describes the source at its sample,
not proof that the same state is still current at the hub. Count known queue
age before sending and expire remaining validity on the hub's monotonic clock.
Do not treat unmeasured one-way transit as fresh time or use cross-host
wall-clock subtraction. With no trustworthy transport age bound, hub coverage
remains advisory for decisions requiring a current observation. Expiry must
work without another host response or subscriber. Use the existing hub
liveness timer or a bounded local wake; no per-host poller.

## Subscriber

The existing authenticated fleet SSE stream carries
`inventory_freshness_changed` events; its hub continuity and event cursor
remain independent from a spoke revision. The hub exposes current retained
coverage and its matching cursor for first attach and full reconciliation.
Read this snapshot from the hub cache rather than probing the spokes.
Reconnect with the same hub epoch and last applied event; on a retention gap,
epoch change or unsupported version, do not apply old deltas as new evidence.
An event denotes observed coverage, never control or permission to act.

## Acceptance

- A real authenticated hub stream receives local coverage after connection
  and publishes fresh, expired and withdrawn states without any SSH or
  remote discovery operation triggered by the subscriber.
- Same-epoch older revisions, superseded epochs, malformed or oversized
  payloads and mismatched spoke identities cannot change the active view.
- Late delivery, queue overflow, reconnect, hub cursor gaps, and either
  mixed-version direction preserve explicit uncertainty and do not renew
  old observations.
- Existing fleet/session stream, scoped RPC admission and HTTP fallback
  remain compatible. No new daemon, listener, configuration or rollout.
