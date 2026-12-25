# Optional promotion-control and original-source witness

The manual `installation-context-full.yml` portfolio `promotion-controls` runs
the actual-Git retirement cases, their workflow guard and two full-source
reconstruction cases on an ephemeral Ubuntu runner, with a 100-second packet
deadline and a five-minute setup/job envelope. It records the exact checked-out
commit and parents, uses read-only permissions and no persisted credentials,
and does not expand required PR CI or the promotion unit portfolio.
The cases prove repeated deletion/rename preservation through real composition,
ordinary declassification, pinned-Main selection and artifact recomposition.
Recorded ownership cannot be removed to reactivate a deleted Dev workflow.
The source cases retain every raw Git blob and mode despite export attributes;
the original-build case invokes the actual helper CLI without a qualification
receipt, while the qualified-source case preserves its existing contract.
It is not a live controller, artifact-reuse or late-merge race qualification.

```bash
gh workflow run installation-context-full.yml --ref <published-branch> \
  -f portfolio=promotion-controls
```
