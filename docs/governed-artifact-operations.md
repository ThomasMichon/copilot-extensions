# Operating governed Python artifacts

This guide explains how to interpret qualification and installation evidence,
handle feed lag, and retain a usable rollback. It does not enable artifact
consumption, publish a release, or authorize a feed or runtime change.

## Identify the evidence before acting

| Evidence | What it proves | What it does not prove |
| --- | --- | --- |
| [Candidate release-lock inputs](../bundle/README.md) | Deterministic source requirements and target markers | Exact versions, permitted bytes, or approval |
| First-party manifest and attested release index | Exact first-party bytes and provenance for the selected release | Runtime closure, private-feed availability, or redistribution rights |
| [Exact runtime profile](../efforts/active/governed-python-artifact-promotion/exact-profile-contract.md) selected by the installation authority | Exact wheel closure and approval for the bound release, component, Python ABI, platform, and capability | Successful acquisition, installation, or health |
| Install receipt and native health | The installed generation, selected mode, lock identity, and effective capability | Health of an untested target or continued availability at the feed |

Record the selected release, artifact or source identity, profile digest,
target, capability, and installer disposition. Record private feed selection,
auth/access details, and operator receipts only in the adopter's protected
evidence store. Public records can reference portable identities and hashes;
they cannot establish a private feed's policy or availability.

## Diagnose feed lag without changing the selected profile

First confirm the selected release and actual interpreter tags against the
approved profile. Then compare its exact wheel file and digest with the
installer's configured-feed evidence. A visible version without the matching
file for this ABI or platform is not a successful match. A healthy feed for
one adopter or target is not proof for another.

| Observation | Operator disposition |
| --- | --- |
| The approved index or exact file is not present, or a qualified endpoint is temporarily unavailable | Record an availability gap. Keep the incumbent or let the existing installation authority select permitted, verified source mode. Source mode must freeze and admit a distinct exact closure before construction. |
| The operation is blocked by seasoning, revocation, or another dependency policy | Preserve the reason. Reuse only unchanged, still-admitted inputs. Source mode may select a different admissible closure if policy permits it; it may not include the blocked input. |
| Wrong digest, changed metadata, failed attestation, unauthorized redirect or source | Stop the candidate. Do not treat an integrity or authority refusal as feed lag; do not bypass it by trying another source. |
| Requested accelerator is unavailable or unqualified | Preserve the selected capability and incumbent. An available CPU lane is not authorization to change an existing accelerator selection. |

Do not guess the length of a feed lag, relax a pin, or add a public index to
make a managed install pass. Recheck by the existing admission owner when
trusted availability changes. The [feed-evidence design](../efforts/active/governed-python-artifact-promotion/feed-availability-validation.md)
keeps prepublication feed qualification separate from install-time admission.

## Retain evidence, then prove rollback before retirement

The release/artifact owner retains immutable subjects, manifests, attestations
and release receipts. The installation owner retains admitted inputs and the
completed runtime generations they support. Retain the selected generation
and its compatible rollback target through construction, cutover, drain and
rollback settlement, including any reference from an independent consumer.
Keep any required notices or source materials with the exact artifact or
delivery receipt they describe.

Measure compressed transport, retained wheel inputs, and installed logical
and allocated bytes separately. Count physically shared data once and verify
whether an independent consumer still starts after retiring another
consumer's references. A prospective retention policy needs an owner-approved
storage budget, retention horizon and independent survival evidence; the guide
does not specify a new GC job or authorize removal. If leases, references, or
rollback custody are ambiguous, leave the retained data in place.

Rollback is an installation-owner operation, not a new resolution of the
historical lock. Select a compatible already-completed generation under its
existing retention and selector custody, verify its receipt, and check native
health after switching. Preserve the old selection on failure. A partly
constructed generation, missing exact retained inputs, or a pointer change
without a healthy running process does not prove rollback. Follow the
[install contract](install-contract.md) for construction and retirement.

## Review provenance and licensing before distribution

The [publisher checks](pipelines.md#promotion-artifact-transfer-signing-and-publication)
show that first-party notices present in source survive packaging. Neither
notice preservation, a passing hash check, an exact lock nor a wheel-delivery
envelope decides licensing or redistribution rights. Public output remains
first-party artifacts and portable metadata; it does not contain third-party
runtime wheels.

Before proposing any different delivery, bring the distribution and version
list, upstream notices and source-material references, intended recipients
and channel, and unresolved obligations to the distribution decision owner.
Leave unreviewed material out of publication. An empty materials list is
not a determination that no materials are required.
