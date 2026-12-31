# Optional owned Windows jump probes

The manual `installation-context-acceptance.yml` selection `ssh_headless=true`
runs the focused Linux portable suite and Windows ARM64 lane, with native ARM64
and emulated x64 Python parents, when other selectors remain false.
The Windows lane downloads the pinned public OpenSSH 10.0p2 ARM64 archive, verifies
archive and client hashes plus Microsoft signing, and runs the bounded
`agent-ssh` `test_headless_probe_windows.py` packet. It installs no SSH service,
enrolls no keys and contacts no SSH host.

Each console/GUI parent drives the actual probe through two resolved SSH jump
hops to an inert console-subsystem proxy. Two cycles cover transport deadline
and cancellation. Native Job members are pinned before teardown; evidence
requires their retirement, zero visible terminal windows or focus changes,
and no inherited descriptor metadata in the proxy. An intentionally visible,
test-owned canary must first be observed and retire, so an unavailable desktop
cannot pass as zero windows. Its window owner must match the spawned canary
PID; an unrelated terminal cannot validate observer sensitivity.
The fixture refuses shared hosts before native
work. Run no desktop reproduction of an unqualified path.
Each native parent also edits one controlled profile in place while retaining
the original cached config. The real selected client's metadata must observe
the new hostname and jump route without mutating that cache or dialing a host.
The same real metadata boundary also preserves explicit programmatic proxy
fields/options while allowing a CLI proxy selection to override them.

Mocked route/probe contracts are available through the contained `ssh-manager`
and `agent-ssh` targets. This lane establishes only its exact source/client/
parent combination, not authenticated remote reach, a released payload or an
authorized installed rollout.

The opt-in `installation-context-acceptance.yml` dependency-compile selection
also runs independent registered-marketplace provider and inventory partitions
on Linux and Windows, each retaining a six-minute job ceiling.
`tools/test_runtime_marketplace_source.py` uses real registered catalogs,
installed ledgers, independent Git clone/fetch and canonical preparation.
A test-owned Git transport maps synthetic declared remotes to independent local
repositories; no production origin or feed is contacted. Controls reject a
cache-created commit absent from upstream, preserve an older installed commit
when Main advances, refuse source/version/registration/ledger changes and
ambiguous caches, and separate two marketplace owners.
`libs/plugin-resolve/tests/test_native_git_inventory.py` preserves existing
ordinary inventory behavior and qualifies the reusable registered-cache proof.
These fresh isolated fixtures qualify the explicit provider, not normal
bootstrap, the production dependency closure, installation speed or rollout.

Bridge's on-demand `tests/test_venue_path_length.py` exercises ordinary
preparation and registration with an independent synthetic native installer.
Run `tools/run-tests agent-bridge --test-file tests/test_venue_path_length.py --allow-explicit-tiers`.
The Windows packet reproduces native `WinError 267` at the older nested home,
launches a real Python child from the compact replacement, preserves older
bytes and unrelated settings, reuses the completed home without another
installation, and separates plugin/source/revision identities. Native boundary
controls cover 258-unit success, 259-unit refusal, UTF-16 surrogate pairs and
already-completed reuse; a genuinely deeper root refuses before installation
or settings publication. Portable controls retain POSIX layout. It uses no
live Copilot, feed, service, runtime deployment, OS policy or shared cache.
Native cases skip outside Windows; this is not hosted unit-only CI admission.

The collected-source fixtures `test_source_native_owner.py`,
`test_source_profile_native.py` and `test_source_simple_native.py` use committed
account-isolated inputs and the existing complete-application provider. POSIX
isolation covers canonical libraries and copied bootstrap/API lookups before
the fixture commit; changing `HOME` alone is not sufficient. Their assertions
use application construction, `.venv`, completion and success evidence rather
than treating a legacy deployment manifest as application currentness. The
source-only controls in `tools/test_native_application_fixture.py` substitute
Git and construction actors; they do not qualify a native build or installer.
Native scenarios retain their existing separate execution gates and budgets.

The opt-in `installation-context-acceptance.yml` admitted-source jobs also run
`tools/test_manager_source_install.py` and `tools/test_manager_source_native.py`.
Profiles, refusal controls and Manager reuse run in disjoint partitions on
each host, retaining the existing six-minute job ceiling rather than combining
every native source scenario into one growing serial job.
Its separate `normal` partition exercises
`tools/test_installer_source_build.py` against the real, hash-pinned
Setuptools 84.0.0 wheel. The workflow acquires that fixture before the
loopback-feed tests; the tests themselves make no external requests.
For local qualification, `TEST_SOURCE_WHEEL_REAL_BACKEND` names an already
acquired copy of that exact wheel. Without it, the same native constructor
controls use a small synthetic backend. Neither variant installs a host runtime
or changes a service. Controls cover per-project hits across fresh retained
workspaces, library-only source changes, explicit unsupported-contract misses,
pre-completion archive/content refusal, backend source/tool mutation and clean
retry. POSIX source-mode cases remain explicit skips on Windows.
Changing request witnesses or Windows Job ancestry must not change a wheel's
build identity. Job ancestry still reaches the owned build children, and other
build-environment changes continue to invalidate reuse.
Distinct build-requirement groups use independently admitted tool environments;
the lower-bound control also runs with the real backend. A synthetic
conflicting-pin control checks each actual backend's installed version and
fresh-slot wheel reuse without unioning incompatible requirements.
The phase controls prove that all selected groups finish acquisition before
offline construction, then remove the fixture feed's routes and require no
additional requests while the real constructor completes. Deterministic clock
controls give acquisition and offline work independent allowances, identify
the expired phase with its original deadline cause and preserve non-timeout
integrity refusals. Phase diagnostics stay on stderr; unsupported fallback and
the caller's subsequent installation are outside offline timing.
Every verified work unit renews its phase deadline, while transport emits only
at the existing bounded heartbeat interval and phase boundaries, not per file.
`test_manager_source_native.py` exercises the real standalone Manager adapter and immutable
constructor with a complete synthetic Manager/process-owner wheel closure:
offline construction, retained reuse, changed binding, missing first-party
input and failed-candidate selector preservation. A configured synthetic Git
source additionally traverses real native feed admission, source builds and
Manager `self_install`; a fresh Python process reuses its completed generation
with the feed unavailable and construction forbidden. The completion marker
and receipt remain unchanged, and the feed observes no additional requests.
Both invocations test an absolute selected UV with no UV on PATH, and a UV
command selected from PATH. Changing the authenticated feed account or native resolver mode subsequently
requires ordinary source admission instead of reuse; corrupt completion
evidence still refuses before cold admission. The same hosted Manager jobs
also alter a receipt URL, an installed archive digest and installed origin
JSON; each requires an integrity refusal, not cold repair or another feed
request. A real installed-module health failure still requests source repair. They
run package-version parsing and actual update-check regressions for source,
source-profile and repaired generations.
This does not qualify the production Manager dependency closure, default
marketplace bootstrap or performance. Fast adapter and self-install
contracts remain in the ordinary `worktree-manager` suite.

Native feed-capture controls exercise account changes and password rotation
through named environment, embedded URL and netrc credentials. They compare
the real keyed opaque identities, retain stable unchanged captures, and make
no feed request or machine credential-key write.

The same file's `test_native_capture_first_touch_is_stdlib_and_payload_local`
copies only canonical installer resources into an isolated payload and runs
the actual native capture in a fresh `-I -S` process. Repository and site
packages are absent; poisoned ambient imports cannot supply Packaging or
profile/build tools. Real retained UV projections preserve named authentication
bytes and capture identity, and retain offline, unsafe-index and insecure-TLS
refusals without an HTTP request. This qualifies the shared capture mechanism,
not admission-tool installation, normal-consumer enablement or a live feed.

`libs/payload-invocation/tests/test_runtime_admission.py` exercises the actual
opt-in SDK generator and copied toolkit in an isolated process. Its complete
entry-module imports, configuration and native-template checks reject repository
Manager/CLI/publishing adapters and assert payload-local first-party locations.
`tools/test_runtime_admission_toolkit.py` then exercises real source acquisition,
canonical preparation, native feed/lock capture, wheel admission, source building,
offline immutable construction, health and completed-generation reuse using only
that copied toolkit. A separate witness admits the actual dependency-free
Packaging seed, imports every toolkit entry in that interpreter and validates
both a complete profile and an incomplete-closure refusal. Its installed
distribution inventory contains only the selected Packaging wheel.
That cold interpreter also imports the toolkit's actual `agent_procutil` and
executes both canonical aggregate-wheel retention APIs. Exact selected bytes
survive retention; a changed transport digest or insufficient byte budget
refuses without changing the caller's input. No alternate extractor or
fixture-injected process helper supplies those paths.
These run in the source-build `toolkit` partition on Linux and Windows
(`dependency_compile=true`), separately from the source/profile and constructor
cohorts. This preserves every witness within the unchanged six-minute job
limits without expanding required unit CI.
The credential-free fixture retains the existing deterministic opaque-identity
seam; keyed authentication and credential-key ACLs have independent controls.
This is fresh toolkit-delivery evidence, not first-tooling admission,
normal-consumer enablement, production feeds or performance qualification.

`worktree-manager/tests/test_runtime_source.py` copies the actual Manager
package, process helper and runtime resources into both installed layouts:
retained slot payloads and wheel-owned `_runtime_assets`. Fresh `-I -S`
processes resolve a real local source while forbidding the Manager installer
and CLI imports. A preloaded private retained-runtime alias cannot satisfy
the public lease import; its actual loaded file must belong to that installed
layout. Both cases reproduced the missing-helper failure before the lookup
was routed through the existing read-only resource owner.

The existing Linux/Windows Manager source-build partition now uses the canonical
owned test boundary and isolated homes rather than bare pytest or a forged
contained marker. It retains the original admission/reuse files and separately
runs the source-acquisition file, including both installed layouts. The
six-minute job limit is unchanged; child packets retain explicit 300/120-second
bounds and fail on unsettled cleanup or a failing child. Integrity tests retain
all tamper refusals even when completion rejects changed evidence before the
detailed input owner. The freeze-deadline witness expires only after a real
buffered-file copy, not through an unused digest seam.
The acquisition packet explicitly binds Manager and its declared first-party
helper sources; validator tooling does not install Manager. A site-free child
checks the actual module origins through the same owned workflow boundary.
Acquisition fixtures use the existing compact `src` temporary-directory pattern
to keep nested local Git paths within Windows limits without changing runtime
paths, global Git settings, test selection or deadlines.

`tools/test_runtime_profile_bootstrap.py` also runs runtime source-policy and
actual wheel inspection in a fresh isolated Python process with the Manager
installer, promotion and publisher modules explicitly refused. Pure owner
controls preserve the single semantic inspector, byte/metadata refusals and
promotion's additional first-party source check. These are narrow import and
validation contracts, not complete toolkit packaging or admitted-tooling
consumer qualification.
Manager inventory/update fixtures select the shared configuration root through
`WORKTREE_MANAGER_ROOT`, not an attribute patch on the installer re-export.
The unsupported-source case reads that actual policy before forbidding engine
submission, retaining the refusal contract across configuration-owner changes.

`tools/test_runtime_source_reuse.py` covers bounded persisted evidence admission,
changed current selections, missing completed receipts, source/receipt corruption, current digest denials
and consume-time invalidation. Nonordinary selected slots, including dangling
links, refuse rather than becoming cold-source availability. The same constructor must refuse to construct
from a reuse-only receipt. Pure caller controls distinguish typed installed
health repair (which releases custody and reacquires real source inputs) from
integrity failures (which never trigger fallback). Prepared-source publication
also tests bounded Windows transient-lock retries without retrying permanent
errors or extending the original deadline.
Expired source-lock consumption retains an active typed subprocess timeout
and its diagnostics; successful consumption still checks the outer deadline.
