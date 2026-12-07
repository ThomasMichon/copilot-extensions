# Public toolchain metadata deadlines

The public toolchain resolver accepts the caller's monotonic deadline without
changing governed-feed selection, seasoning, or hash requirements. All package
metadata requests share that deadline. Response status, headers, redirects and
body reads cannot extend it by continuing to deliver bytes. Deadline-bound
requests use a finite, isolated Python child so DNS, address attempts and proxy
CONNECT negotiation share the same budget; expiration kills and waits for that
request child rather than abandoning a resolver thread. Calls without a deadline
retain their in-process fetch behavior.

`tools/test_seasoned_public_feed.py` exercises finite and trickling responses,
including chunk framing, redirects and HTTP errors, over fixture-owned local
sockets. It checks timer/thread and request-child settlement as well as deadline
failure, including stalled DNS and trickling HTTPS proxy negotiation.
`tools/test_public_toolchain_source.py` checks shared-budget exhaustion and
forwarding through the existing toolchain-lock owner. These socket/thread tests
are separate from the actor-free promotion-unit packet; they do not establish
native installer, private-feed or installed maintenance qualification.

## Source-only local composition

`tools/test_promote_release.py` includes real-Git local-composition fixtures:
exact committed source despite staged edits, Main plugin/standalone/library
version retention without bump allocation, pending changefile preservation,
foreign repository/index isolation, repeatable output and scratch settlement
on selection failure. These fixture-owned process tests remain separate from
the actor-free promotion packet. `test_source_objects.py` in that packet
checks raw-blob batching, Git-environment filtering and delegation/cleanup
through substituted existing owners. Neither packet qualifies installed
publication, native maintenance or application adoption.
`tools/test_local_runtime_promotion.py` adds real-Git escaping-symlink fixtures
for Linux's native checkout semantics, covering manifests, parents, standalone
versions, fallbacks, templates, the catalog and changefile directories/files.
Actor-free preflight cases cover all version destinations before any write.
The same real-Git packet exercises generated LF command wrappers under declared
CRLF checkout attributes and `core.safecrlf=true`, both in ordinary staging and
inside an ignored generated application. Canonical composition scopes the
round-trip-check override to those staging commands; attributes still normalize
the stored blobs, and neither working bytes nor repository/global Git settings
are rewritten.

## Complete local application preparation and reuse

Run `tools/test_local_install_reuse.py` with the existing bounded test runner
for real first-party wheel/profile bytes, unchanged complete reuse, and changed
source, composition, wheel, application, target, extras, policy or toolchain
refusals. These fixtures neither build another wheel nor install an application.
The small preparation batch, worker-failure-versus-cache-miss and retained
toolchain/deadline controls live in `promotion_unit_tests/test_standalone_artifacts.py`.
Source-object controls also exercise the caller budget inherited by canonical
Git operations and the scratch-cleanup reserve inside that same deadline.

`test_copied_application_qualifies_after_the_prepared_source_is_removed` in
`tools/test_local_install_source.py` separately invokes a real copied application.
Its Windows-only marker-sensitive case omits a dependency in the native profile
and verifies offline locking/execution do not introduce a cross-target marker
branch. Windows preparation currently requires a standard CPython target;
unsupported interpreter variants refuse before emitting the application.
These source fixtures do not qualify installed service/continuity outcomes.
The separate installer-child executable-spelling failure remains tracked in
[issue #12253](https://github.com/ThomasMichon/copilot-extensions/issues/12253);
do not report its installation cases as passing preparation evidence.

## Prepared Manager footprint: explicit Windows lifetime

The on-demand `tools/test_application_footprint.py` native case consumes an
already prepared footprint through `MANAGER_PREPARED_FOOTPRINT`.
`MANAGER_NATIVE_LIFETIME=1` explicitly selects actual daemon survival beyond
the setup caller; the ordinary contained-test lane remains unchanged.
It uses private roots and IPC plus the canonical renewable daemon-test lifecycle,
and requires exact instance cleanup to settle. It is not a host rollout.

The `repeat` case proves real staging/full setup, app/global command routing,
neutral setup with the input concealed, durable-state preservation and unchanged
slot code. Set `MANAGER_UPDATE_FOOTPRINT` to a second canonically prepared frozen
candidate to select the `update-reverse` case as well. That case requires a
distinct generated version and exercises rejected input followed by corrected
installation, incoming staging without selection, actual installed-consumer
update/repeat, compatible reverse selection and live generation-specific health.
An omitted second footprint skips that case, not an update pass.

Set `MANAGER_UPDATE_REPOSITORY` to an owned local fixture repository with
explicit Main and candidate Dev refs to select `default-update`. Its baseline
must contain the application-root update adapter. This case runs the installed
`update --target worktree-manager` command twice, including real acquisition,
packaged promotion/footprint production and incoming setup. It requires live
incoming routing after caller Jobs close, unchanged old/new code trees and
preserved durable state. An authenticated subscriber is retained and renewed
during the unchanged repeat, then released on exit: the same-PID assertion
requires actual consumer demand, not suppression of Manager's normal idle
shutdown. The incoming interpreter also probes its own control-health contract.
The fixture's selected Dev ref is isolated test input,
not publication or qualification of unmerged source as the real merged branch.
An omitted repository skips this case, not a default-update pass.

The `same-source-repair` case first establishes the fixture's source/profile
through its installed producer, removes only that slot's `application.json`,
then runs the same installed update twice. It requires a distinct `.repair.<id>` slot,
unchanged damaged-slot bytes/mtimes, preserved state, ready incoming service
and same-PID reuse under renewed consumer demand. The missing declaration must
not select the legacy installation path. It uses the same private lifecycle
and exact cleanup as `default-update`, not a host repair.

Use the existing prepared tooling/test interpreter, with PATH `uv`:

```powershell
$env:MANAGER_PREPARED_FOOTPRINT = '<baseline-footprint>'
$env:MANAGER_UPDATE_FOOTPRINT = '<incoming-footprint>'
$env:MANAGER_UPDATE_REPOSITORY = '<owned-local-fixture-repository>'
$env:MANAGER_NATIVE_LIFETIME = '1'
& $testPython -m pytest tools\test_application_footprint.py -k full_setup
```

These are explicit integration controls, not additions to required unit CI.
Keep Main/Dev production, release, clean-OS and authorized installed-adoption
evidence separate.
