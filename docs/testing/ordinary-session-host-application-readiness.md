# Ordinary Session Host application readiness

Driver's explicit `tests/native/test_session_host_application.py` constructs a
first-touch locked application through the existing build/install owners, then
removes its construction inputs before invoking the installed front door.
It measures package preparation, staged first installation, retained installation,
cold delivery-to-ready and separate cold/warm launch-to-ready intervals. Readiness
requires the real TCP HELLO to identify the owned Python ACP child; both launches
also complete literal TCP/WebSocket exchanges and exact cleanup.
The `driver_application_readiness` JUnit suite property records measurements,
not performance-budget acceptance or native Copilot input readiness.
The separate live-replacement variant constructs a second, byte-distinct
application generation through those same owners. While the original Host and
child are live, it stages the incoming slot without changing current selection,
activates it, checks both old PID/birth identities and exchanges another literal
request through the original broker. It then qualifies a fresh launch from the
incoming slot and preserves both completion markers. Its timings use the
separate `driver_application_live_replacement` JUnit property. This is bounded
synthetic ACP package-replacement evidence, not headed CLI or SDK lifetime proof.
The rollback variant reinstalls the original completed slot while a Host from
the replacement is serving. It checks both current/last-good selectors, unchanged
global launchers and completion markers, the selected interpreter's actual
generation bytes, and the same live Host/child identities with another literal
broker request. Each actual Host writes a fixture-only PID, generation, prefix
and module-path observation, checked against its broker identity and expected
slot before changing selection. A third launch exercises the restored selection.
All variants launch through the installed global command; rollback timings use the separate
`driver_application_live_rollback` property. This is current-source generation
rollback, not a historical installed-binary or native Copilot compatibility claim.
The existing 300-second construction boundary and ordinary runner containment
remain; the governed feed is an explicit prerequisite. Select only this file with
`--allow-explicit-tiers --test-timeout 300`. This private first-touch application
is not an installed operator runtime or fresh-OS/native SDK qualification.
