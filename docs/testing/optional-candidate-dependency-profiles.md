# Optional candidate dependency profiles

The installation-context Python `runtime-profile-policy` reader has no
site-package dependency. `libs/installation-context/tests/test_runtime_profile_policy.py`
exercises a fresh configured adopter with no installation, profile or approval
file, real owner-bound overrides and an actual `-I -S` CLI process.
`test_runtime_deployment_adapters.py` preserves matching native policy parsing
and publication holds, including malformed profile fields. Pure selection,
owner-binding and CLI dispatch controls live in
`tools/promotion_unit_tests/test_runtime_profile_intent.py`; only these pure
controls join required unit CI. These checks prove configuration-policy input,
not a permitted CPU wheel closure, authenticated profile release or native
engine construction. The manual `runtime_profiles=true` acceptance selector
runs the actual readers on Linux and Windows.
The Windows lane enables test-only PowerShell phase markers on stderr.
On a subprocess timeout, the failure retains the parent start timestamp and
child entry, native compilation, path, installation and deployment-reader
markers to distinguish cold startup from reader work. The deadline remains
30 seconds; tracing does not retry or admit a timed-out decision.

`tools/run-tests agent-worktrees --test-file
tests/test_python_installer_engine.py` covers the canonical candidate engine,
including explicit declared extras. Its offline synthetic packages exercise real
UV construction, installed-origin health, immutable profile reuse and refusal of
an unavailable extra dependency before completion. They also retain the original
base fingerprint and preserve an existing active selector on failure. These are
on-demand construction controls, not additions to the eligible-unit packet.
`tests/test_installer_content_reads.py` in the same development runner exercises
real threaded content comparisons: four-reader/pending-work bounds, ordered
errors, main-thread shutdown cancellation, caller-thread progress, progress-sink
failure settlement, deadline settlement, mutation refusal and cleanup. The canonical
`installer_retained_content.py` helper is synchronized through the existing
installer materializer; source construction retains its current progress contract. Its
case-distinct filename control requires a case-sensitive native filesystem.
The promotion packet's retained-input fixtures use a deterministic serial
scheduler only for their existing overlap/remapping contracts; those unit
results do not qualify concurrency.
The existing native candidate-profile lane also runs
`tests/native/test_retained_worktrees_construction.py`: a real materialized
Worktrees graph, an empty private UV cache, installed provenance preparation,
full installed health and settled retained-source cleanup under the original
480-second cold-construction watchdog. It never publishes a runtime selector.
The candidate-engine file also exercises explicit `local_packages` role closures against real
UV and fresh interpreters: client-only omission, a service's transitive local
closure, complete source retention, immutable reuse without construction tools,
receipt drift and excluded installed-distribution refusal. Incomplete direct or
transitive selections must fail even when prereleases are enabled; they must
not complete a candidate or change the active selector. The caller supplies
role policy; these controls do not add a second dependency resolver.
The manual `installation-context-acceptance.yml` selector
`candidate_profiles=true` runs those focused real-UV profile controls on fresh
Linux and Windows runners without enlarging required PR CI.
They do not prove a production extra graph, hosted feed access, a native support
matrix or required release enforcement. The
[feed-construction effort](../../efforts/active/feed-construction-release-gate/README.md)
retains those open acceptance gates.

The independent `chat_construction=true` selector runs both the 180-second
acceptance and 600-second complete contained Chat lanes on the same candidate
on Linux and Windows with Python 3.10 and 3.11. Preparation explicitly binds
`UV_PYTHON` to the setup step's interpreter rather than allowing an unrelated
managed Python to change the advertised floor. Python 3.11
constructs the actual client role from independent Chat/library source
distributions using the wheel's unchanged canonical engine, verifies the exact
installed closure and immutable reuse, then invokes the slot-local canonical
retention launcher after deleting source inputs. Python 3.10 retains core/client
qualification and explicitly refuses construction before creating a runtime.
Foreign import scopes and attempts to prepare a completed slot must refuse.
This optional lane does not publish a selected installation, create a host,
prove a governed feed or qualify native subscription/adoption.
`tools/test_standalone_qualification.py` checks its explicit opt-in, literal
hosted runner routes, retained default-lane exclusions, interpreter binding and
exact acceptance/full commands. Deterministic workspace clock-boundary controls
also require forwarded owner timeouts to stay within the original 60-second
budget; no floating-point tolerance is added to that assertion.
