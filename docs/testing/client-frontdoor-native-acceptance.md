# Client frontdoor native acceptance

The Fleet test helper gives **wheel construction only** a 60-second budget,
separate from its 30-second native-command and source-distribution
budgets. This covers cold setuptools import, canonical resource checks and file
copying, not a product/runtime or publication deadline. The local-Gateway
distribution proof installs the real wheel offline and runs independent
60-second SDK probes for both supported identity profiles and normal/UNKNOWN
recovery. This probe-only allowance includes cold cryptographic imports; the
shared native-command default remains 30 seconds and product/effect deadlines
are unchanged. Each probe uses a minimal pytest-free consumer with real TLS,
the SDK caller and native owner, not another test collector. On slower hosts,
select each matrix case separately under the 120-second qualification
envelope. A prepared qualifier with `pytest-timeout` may instead share the
session's immutable wheel across the module, enforcing 120 seconds per case
(including setup/teardown) inside the existing 600-second component envelope.
Every installed consumer remains a fresh process and target; this is artifact
reuse, not cached execution evidence. No fixture or source callback is readiness proof.

The preparation Gateway's real-Git functional fixture selects the existing
supported 30-second acquisition configuration for repeated source pulls.
Production defaults to 15 seconds and caps selection at 30. Separate
controls assert the default and a real authenticated deadline refusal;
this does not relax the source owner or Gateway's execution limits.

`fleet-manager/tests/test_client_frontdoor_native.py` separates the real
construction prerequisite, concurrent independent registration owners, and
platform command/exact-rerun behavior. The constructed client remains the real
offline installed distribution; no construction, health, publication or
registration primitive is mocked. Per-case 90-second, wheel-build 60-second,
registration-child 60-second and command 20-second bounds remain unchanged.
Each registration case uses actual owned command withdrawal at teardown so a
different test's directory cannot become its registration authority.

On slower native Windows hosts, run each native case as a separate
`PYTEST_ADDOPTS=-k` selection through
`tools/run-standalone-tests.py`, retaining its 120-second caller bound. Use
`construction_prerequisite`, `owners_serialize_and_reuse` and
`commands_and_exact_rerun` in separate invocations. Each registration/command
case still constructs its real prerequisite through the shared fixture; the
separate construction case asserts the prerequisite's own contract. An owner
selection may instead include `construction_prerequisite or owners_serialize_and_reuse`
so the first test owns construction's existing 90-second clock before the
independent-owner case's own 90-second clock begins. That pair still has the
same 120-second caller bound; it is not a function-only timeout exemption. A missed
stage deadline is still a failure, not a reason to omit health, skip an
assertion or extend the timeout. Ordinary ownership/fault cases remain in
`test_client_frontdoor.py`; the periodic standalone suite discovers both files.

`fleet-manager/tests/test_client_recovery_native.py` separately exercises the
real construction prerequisite, installed `recover-retained` CLI, actual
platform commands/exact repeat, and concurrent independent installed owners.
The CLI uses independently signed synthetic evidence valid at the real wall
clock; no health, constructor, publication, clock or registration primitive is
mocked. Existing build/constructor/owner/command/test/caller deadlines remain
unchanged. On slower native hosts, select `construction_prerequisite` together
with one of `cli_transition`, `commands_and_exact_rerun` or
`independent_installed_retained_recovery_owners` per bounded invocation.
`test_client_recovery.py` contains separate real-trust/physical-proof behavioral
and fault controls, using explicitly labelled unit health stubs rather than
claiming native proof. Split large behavioral selections into disjoint bounded
groups when needed; an earlier timeout remains a failure, not a waived gate.
The synthetic frontdoor, withdrawal and retained-recovery fixtures copy only
the verified launcher resources. Native interpreter import-policy installation
is a separate required constructor step, not an implicit probe in copy-only
fixture preparation.

`fleet-manager/tests/test_client_generations.py` exercises lineage initialization,
exact legacy-floor import, request/generation reservation, physical root intent,
no-replace publication and refusal/retry using real SQLite and native owners.
Reservation controls forbid artifact-content reads under central writer custody
and change current trust, expiry, target and stage retention at acquisition.
Committed competing requests still fence stale floor/request/generation input;
the private in-memory authentication scope cannot become reusable evidence.
Independent-process reservation races commit one current request; exact retry
cannot reclaim it. State-only selected-owner fixtures exercise conservative
retirement refusal, not successful publication. Tombstone commit interruptions,
malformed fences and delayed generation holders exercise durable refusal without
waiting for old generation custody or deleting runtime/configuration bytes.
`test_client_generation_construction.py` separately exercises actual installed
generation health and direct commands while predecessor custody remains held.
For bounded native selections, run the initialized-predecessor case on its own;
run `installed_predecessor_preparation` together with
`real_installed_replacement_starts_with_legacy_construction_and_retention_still_held`.
The explicit prerequisite owns its existing 90-second clock before replacement
startup's separate 90-second clock; retain the 120-second caller bound and
45-second constructor-child bound. Use the canonical environment admission,
isolated HOME and process containment for exact file/node-ID selections.
For forward retry/reinstall, select `forward_generation_preparation` with exactly
one of `same_generation_retry` or the `forward_reinstall` parameters `same`,
`higher` and `failed-health` per bounded invocation. Direct commands must leave
the completed fingerprint and file inventory unchanged without relying on
inherited bytecode-suppression flags. Failed installed diagnostics must preserve
the usable predecessor and newly admitted floor.
The same-release native case also retries the older constructed generation
without reclaiming current authority. Run `retired_generation_stays` separately
to prove a retained immutable runtime remains directly usable after its
non-destructive lifecycle tombstone, cannot reconstruct, and does not block
successor startup.
The factory-owned ordinary roots avoid adding a test function's name to every
native runtime path; this is not qualification of overlong Windows executable
or working-directory paths.
The separate `test_client_construction_native.py` selector
`native_launcher_uses_private_short_temporary_path` keeps an overlong candidate
home while exercising two actual retained-supervisor launches and native
temporary-file use. Only Windows temporary paths move to the ordinary private
runtime namespace; home isolation and existing deadlines are unchanged.

`test_client_generation_frontdoor.py` exercises actual installed default commands,
native copy proofs and durable selection independently from construction.
Run individual outcome selectors on Windows rather than accumulating several
runtime constructions under one caller clock. Controls include exact object
reuse, same/higher-release cutover, actual failed startup, before/after intent
and acknowledgement commits, pending health, canonical copy rollback proofs,
superseded acknowledgement, a bound default directory and foreign/same-byte
commands. Implicit publication still refuses corrupt predecessor proof without
blocking independent successor startup. Explicit incoming target observations
instead prove actual default selection with missing and malformed old copy
receipts, preserving the damaged evidence. Wrong installation/reservation
snapshots and changed physical targets, including same-byte replacements,
refuse before command effects. Original-observation retries also cover both
acknowledgement durability boundaries, native copy recovery over an existing
baseline and foreign same-byte replacements. Before-effect retries retain
fresh-target admission even when the interrupted attempt's proof is lost.
The installed register-console case repeats the original
`--replacement-targets` file rather than silently switching modes.
`test_client_generation_publication_native.py`
pauses an independent publisher after real default health: another process can
construct the successor while targets remain held; resumed acknowledgement
refuses without rollback.
`test_client_generation_withdrawal.py` uses real published commands and canonical
native removal for exact-attempt withdrawal, partial effects, before/after
selection commits, foreign objects, pending publication, same-generation
republishing and delayed predecessor cleanup.
Empty, partial and complete-but-unpublished writes to each withdrawal metadata
document leave commands untouched and permit exact retry. Separate final-name
collision controls preserve foreign metadata through native no-replace
publication. Its independent child pauses before native removal while a
successor reserves, constructs and runs directly,
then proves old cleanup cannot remove the successor's later publication.
`test_client_generation_removal.py` removes actually constructed runtimes
through the existing native remover, including exact retry, partial deletion,
retained-intent corruption, changed root/owner/input, canonical reference
protection, selected-generation refusal and withdrawal-before-deletion.
Pending predecessor commands, recovery-restored baselines and same-byte foreign
successor commands must refuse before runtime deletion. An independent child
pauses native old-runtime cleanup while the parent constructs, directly runs
and publishes a successor, then verifies that publication survives cleanup.
`test_client_generation_legacy.py` separates real legacy preparation from the
delayed effect, with registered/unregistered lanes. Its legacy process is
already inside the version-1 writer before the real copy producer starts; a
forward winner must remain unchanged when that producer resumes. Use exact
lane selections with their preparation prerequisite and keep the existing
90-second item, 120-second caller and 45-second constructor-child bounds.
These are shared-publication controls, not complete delayed cleanup fencing,
selected-command withdrawal, retirement/removal, installer or live-rollout proof.

`test_client_generation_cli.py` checks explicit generation arguments, read-only
reservation recovery, strict separation from version-1 state and legacy-origin
import. A real SQLite fixture with 514 synthetic retained reservations and
retirement records exercises actual CLI page serialization, complete traversal,
exact interrupted-request lookup outside the first page and command-target
inspection. It preserves all database bytes and existing JSON bounds; this is
state-inspection evidence, not 514 runtime installations.
An additional valid SQLite fixture grows beyond 4 MiB and retains exact
inspection, new reservation, exact retry and retirement access while a separate
oversized metadata file still refuses. Target-inspection cases exercise actual
nonordinary command objects plus injected native lease/read failures through
the CLI, requiring the normal refusal without a traceback. Native symlink
creation is explicitly platform-qualified or skipped, not credited implicitly.
Independent actual installed-console cases cover construction/retry,
default publication/retry, exact withdrawal/retry and exact runtime removal/
retry with current independently signed artifacts and real direct diagnostics.
Missing state is never initialized by construction; selected-runtime removal
refuses before retirement. These cases retain the 90-second item, 120-second
caller and 45-second child bounds; they do not prove full installer integration,
whole-installation retirement or live rollout.
Each native case uses short factory-owned and lineage root names to stay below
the native Win32 console-launcher path limit. The hosted Windows fixture's
longer temporary prefix otherwise made its console path 263 characters while
its interpreter remained within the limit. This is not arbitrary
long-executable-path qualification.

The manually selected `fleet-client-generations` portfolio in
`installation-context-full.yml` runs these consumers on native Linux and Windows
at the exact dispatch SHA. Admission and each of the four generation transitions
use separate canonical standalone-runner invocations with the existing
120-second caller, 90-second item and 45-second child bounds. The existing
strict six-consumer oracle checks the combined reports, refusing missing,
duplicate, skipped, errored or failed cases. Reports are retained per platform.
This optional portfolio does not expand required unit CI or qualify a complete
installer, fresh-OS scenario, controller or live adopter.
Positive roots and staging directories use the existing native private-state
creator rather than treating POSIX mode bits as Windows ownership evidence.
The installed consumers exercise explicit owner-private database and generation
metadata creation without weakening the existing ACL or hot-journal checks.
The Windows removal consumer also introduces an explicit public-read directory
grant, requires refusal with the runtime retained, then removes only that
fixture-introduced grant before exact removal/retry. Runtime directories use
the same canonical held-handle current-principal proof as runtime files plus
the existing strict private-grant allowlist; roots and metadata retain their
TokenUser-owner requirement.

The same optional native portfolio separately runs seven real installed
`test_actual_installed_console_managed_lifecycle` cases: exact install/retry,
same-release forward replacement with missing or malformed predecessor proofs,
selected higher-release update, exact uninstall/retry and same-byte foreign
command preservation, plus explicit legacy-origin import/install and exact retry
after predecessor disappearance. The legacy case also refuses a different
origin without altering the selected commands or lineage. Each remains a separate 120-second caller with the
unchanged 90-second item and 45-second child limits. Its distinct `--managed`
oracle requires exactly those seven non-skipped cases; it does not replace or
weaken the original six-consumer oracle. The owner console runs outside the
checkout, and incoming direct/default diagnostics use the actual constructed
wheel. The fixture retains user configuration and checks the monotonic floor.
These are private first-touch installation roots, not fresh operating systems.
`test_client_installation.py` separately covers durable original target
observations, actual producer-copy recovery, interrupted real default health
and refusal to recreate a missing incoming observation after publication.
Its managed legacy-install controls prove imported lower-release and
same-sequence content-conflict refusals before construction, with the old
database and imported floor preserved, plus changed-origin refusal.
Its heavy recovery cases should be selected separately under the same caller
bound. None of these packets qualifies release acquisition, automatic
maintenance, complete host setup, whole-lineage retirement or live adoption.

The agent-free `fleet-manager-client-admission` clean-room scenario includes
those four actual generation consumers alongside admission/revocation/reopen
and missing-resource refusal. Its strict six-case JUnit oracle rejects missing,
duplicate, unknown, skipped, errored or failed cases, including an old
admission-only report. `tools/test_fleet_client_admission_clean_room.py` tests
that oracle; an oracle unit pass or fresh SDK is not a fresh-OS scenario pass.

`libs/versioned-runtime/tests/test_receipt_header_publication.py` exercises
unpublished empty/partial/synced header attempts, abrupt producer death, a
concurrent foreign final-name winner, identity-checked append reopening and the
pre-effect callback boundary. `fleet-manager/tests/test_client_first_publication.py`
checks that initial failures leave no pending owner and that an interrupted
later header cannot poison a previously pending selector retry. Existing strict
receipt/parser and pending-withdrawal suites still cover malformed legacy proof;
the new constructor must not repair it.
