# Cache observation without maintenance

`agent-vault cache-inspect --json` observes the **already-running selected
service's** protected cache. It never uses the caller's cache or starts a service,
even when ordinary cache maintenance is configured as local. Targets come from
the same explicit `--entry PATH[:FIELD]`, `--manifest`, `--machine` and declared
cache-source selection as other cache commands. A request accepts at most 128
targets and refuses larger selections without truncation. An empty selection
reports structural metadata, not credential acceptance.

## Compatibility

The client uses the existing health-only ping to discover
`agent-vault.cache-observation` version 1 from the actual receiving process, then
retains that route and binds the inspection to its opaque receiver identity.
Older, incompatible or rolled-back receivers refuse explicitly. A lost reply
does not cause a retry, another endpoint/provider, or a status/verification
fallback. Existing clients and maintenance operations remain supported.

## Metadata and qualification

The secret-free result contains the selected recovery identity and coordination
state, primary protection format/readability, key-envelope/rewrap-on-next-write
metadata, applicable machine-copy agreement, revocation-ledger size/fence count,
and predicates for each requested target **by ordinal**, never by credential
value or unrelated inventory. Record predicates cover binding, retention
freshness, blocked bindings, pending legacy rotation, generation and relevant
revocation fences. Unknown predicates are `null`, not `false`. Retention
freshness does not establish a provider token's expiration or validity.
Protection labels identify formats; they do not certify every artifact's ACL.

Inspection holds the service's credential mutex and acquires only existing
root-metadata/store locks, without creating missing coordination files.
Bounded before/after witnesses reject changed selections and inputs; lock
witnesses use identity/metadata rather than reading a Windows-locked byte.
Missing, invalid, unreadable, unsupported, busy and changed state remains
explicit and incomplete. Available metadata survives partial observation.
Native Windows primary/key and machine-copy decoding reuse their existing
protection owners; unsupported platform/protection is not inferred to work.

Observation does not acquire credentials, prompt, process password expiry,
warm, populate, refresh, discard records, rotate, rewrap keys, compact revocation
history, publish a replica or repair recovery. Normal request/foreground
accounting, existing-lock acquisition/release, filesystem access-time updates
and ordinary Python import caches are not protected-artifact changes.
Existing `cache-status`/`cache-verify` semantics are unchanged and must **not**
be substituted when observation-only behavior is required: verification may
reconcile legacy rotation and revocations.

Exit 0 means the requested metadata snapshot is complete, **not** that all
targets are valid or that later maintenance is authorized. Exit 2 retains a
valid but incomplete snapshot; exit 1 means incompatible/unavailable transport,
invalid selection or unconfirmed response. Effect owners must recheck their
own preconditions later; inspection grants no maintenance permission.

For a continuity probe, opt in with `cache-inspect --require-primary-coverage`.
This mode requires one selected Vault, a nonempty target list, and a verified
running owner reached over its local Unix socket or Windows named pipe. It
does not try TCP, delegated transports, or a different service. The same
receiver must answer the health and observation requests. Exit 0 requires a
complete snapshot and every target eligible on the **primary**; a complete
snapshot with a missing, stale, blocked or revoked record still exits 2.
Absent or incompatible proof exits 1. With `--json`, the coverage summary
includes only `state`, the opaque receiver incarnation, `covered` and `total`.
This verifies metadata coverage at the observation boundary, not a credential
read, continued eligibility after the request, or a successful runtime update.
Existing invocations and the observation wire protocol are unchanged.

## Validation portfolio

The three actor-free Vault observation presentation controls in
`tools/promotion_unit_tests/test_vault_cache_observation.py` export their
original plugin tests unchanged. They exercise the actual contract validator:
boolean/effectful advertisement refusal, unknown-versus-negative predicates,
secret-shaped extra output rejection and incomplete-snapshot qualification.
The source/test closure is hash-bound; only the presentation contract is a new
coverage target. The separate `agent-vault/tests/test_cache_observation*.py`
packet retains real parser/TCP dispatch, protected I/O, native DPAPI, recovery,
key-envelope and revocation-pressure checks under the contained plugin runner.
Those integration/native effects are not added to required unit-only CI.

## See also

- [Vault README](../README.md)
- [Cache observation effort](../../../efforts/2026/12/13%20vault-cache-observation/README.md)
