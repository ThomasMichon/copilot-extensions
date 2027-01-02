# Projection and decision v1

[Definition validation](../SKILL.md) | [Driving](../../driving-modules/SKILL.md)

Materialize exact input bytes preserving repository-relative paths.
Include the repository config, declared public inputs and local governance.
Never implicitly follow references in the files. Use the reviewed
profile's definition, not a file supplied by the candidate.

The `projection.lock.json` object has `schema: projection/v1`, `module`
(ID), `files` (records `{path,digest}` ordered by UTF-8 path bytes),
`profile` (`{id,digest}`) and `effective` (resolved constraint values).
File digests cover the exact bytes. The lock digest covers RFC 8785
canonical JSON of the object without a self-digest. Use `sha256:` followed
by 64 lowercase hex digits. No absolute paths, timestamps, source,
developer tests, notes, actor identity or hidden cases. Compare the
complete input set, not just previously known files.

Require a builder-produced `decision.json` for this proposal:

- `lock` names the digest. `decision: adopt` can include `objection`
  with `requirement` and `counterexample`. Implement the adopted rule
  until it changes.
- `decision: challenge` includes `clause` and `counterexample`. Stop
  before building. Return the contradiction for reviewed reconciliation.

Check the lock again before build and integration. Missing decision,
changed inputs, different lock or a challenge cannot advance. A fresh
builder decides anew even on identical inputs. Keep proposed changes
apart from the last consistent set; accept lock, adoption and candidate
together. Existing projects with other lock formats need their own
verifier and an explicit compatibility assessment, not a renamed lock.
