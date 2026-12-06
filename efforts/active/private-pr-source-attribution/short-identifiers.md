# Public short-ID attribution

Parent: [Private PR Source Attribution](README.md), Phase 7.
Coordination: #15534.

## Intent and scope

Public codenames may repeat across independent tracking stores. Pairing each
with its existing four-character hexadecimal worktree suffix makes a PR's
producer and originating root easier to distinguish without exposing a
machine name, creation timestamp, full legacy worktree ID or repository.
The pair is still not globally unique and never establishes current custody.

This closes the existing
[private provenance outcome](../../../visions/plugins/agent-worktrees/pull-requests/README.md#provenance-attribution-without-identifier-leakage).
Follow [version-skew-safe contracts](../../../docs/patterns/service-contract-evolution.md):
preserve old inputs and expand readers before relying on changed semantics.

Reuse `root_chain`, the existing encrypted producer/origin payload, and the
Vault-owned shared-key/cache boundary. This slice does not redesign encryption,
allocate keys, change unlock behavior, or take over the parent's other work.

## Proposed representation

Prefer a compound public handle in the existing fields, for example synthetic
`codename=quiet-widget-a1b2 root=steady-bracket-c3d4`. The assigned codename in
tracking remains unchanged. This avoids introducing unknown fields rejected by
older required-metadata validators. Preserve their current grammar and length
limits; never truncate or invent a name to fit them.

Only a validated short suffix is publishable. Legacy/private prefix components
must never be copied into the marker. Records without an available safe suffix
retain their compatible bare handle with an honest diagnostic where needed.
Existing provenance and anonymous-opt-out controls remain authoritative.

Root name and suffix must come from the same validated ownership snapshot.
Respect frozen root publication decisions, chain changes, recreation,
relocation, missing/remote ancestors and root opt-outs. Do not combine a stale
root codename with a newly walked but different root's short ID.

Normal lookup accepts old bare codenames and new compound handles. Preserve
literal assigned handles that happen to end with four hexadecimal characters;
match against actual record data rather than blindly stripping the last word.
Never silently choose among multiple matches. Remote lookup must remain
compatible with the supported old endpoint syntax and apply suffix matching
locally when necessary; no launch or custody transfer follows from a match.

## Delivery

1. Review this proposal before changing behavior.
2. Extend the existing shared publication and lookup seams, with focused tests
   through initial preparation and managed-update callers. Keep repository
   metadata validation strict and retain old-marker acceptance.
3. Update the owning attribution reference and contribution examples, add the
   required plugin changefile, and land through ordinary review and CI.
4. Confirm promotion and authorized installed-path behavior separately.
   Existing local setup/status/verify drives any separately authorized
   consumer adoption; a cache miss does not authorize a new key or unlock.

## Validation

- Producer and root handles carry their own suffixes in initial bodies,
  provider-neutral preparation and subsequent managed comments.
- Typical generated handles, maximum permitted vocabulary lengths, legacy
  identifiers, missing/invalid suffixes and literal suffix-like names retain
  safe, documented behavior.
- Repeated codenames with different suffixes disambiguate; repeated complete
  pairs and unavailable venues remain ambiguous or unavailable, not zero.
- Root changes, opt-outs, unsafe ancestry and frozen decisions preserve name
  and suffix consistency. Public output never contains a full private identity.
- Existing bare markers, encrypted AWI1 tokens and cache-only key selection
  remain compatible. Producer and originating-root identity still round trip
  using synthetic keys without adding a live unlock or key operation.
- The current trusted repository validator accepts emitted handles and
  continues rejecting raw identities, duplicate/malformed fields and invalid
  envelopes. Do not weaken the required check to admit new output.
- Focused unit/contract checks precede publication; required CI remains a merge
  gate. A real permitted installed preparation/lookup is the consumer proof,
  distinct from source tests and from the parent's fleet-adoption gate.

## Completion boundary

This slice completes only after its source, compatibility, release and permitted
installed-path evidence is reconciled. The parent stays Active while any of its
independent Plan or Validation Plan items remain unresolved. Other authors keep
responsibility for their existing PR descriptions.
