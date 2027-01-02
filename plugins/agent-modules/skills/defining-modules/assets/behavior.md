# Behavior record: reserve-last-slot

Adapt the values to the owning contract. Add one record per observable
rule and cross-reference its state table and public examples.

| Question | Example |
|---|---|
| Contract, caller and trigger | `queue/v2`, allocator, reservation request |
| Valid starting state | Revision 4, one free slot, two eligible tasks |
| Identity and ordering | Two distinct request keys expect revision 4; either may win |
| Atomic success | Revision 5, losing task unchanged, one reservation and one launch intent, no worker owner |
| Concurrent failure | Losing request sees conflict; no extra write or effect |
| Replay and precedence | Exact winning request returns its receipt before stale revision check; changed content conflicts |
| Restart | After lost reply, recover the same reservation, no second admission |
| Forbidden observation | Transport acknowledgment alone starts work |
| Limits and unresolved cases | Name the responsible owner, timeout, retry budget and fallback for a missing worker |

For each field specify type, optionality, unit, comparison and malformed
input behavior. State what happens for unlisted events. Separate a
permitted alternative from an unspecified requirement. Public examples
are not the held-out campaign.
